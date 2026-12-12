import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import window_core
import window_executor

"""
library_cli.py - CLI entrance for the library registrations common window.

The target store must be designated explicitly: --store and
--designated-store are both required and must resolve to the same
real path, otherwise the executor refuses with PRODUCTION_GUARD.

Exit Codes:
  0: The CLI ran and returned a business result (includes outcomes like
     BLOCKED, RECOVERY_REQUIRED, NOT_FOUND, FAILED, ALREADY_INGESTED,
     STALE, UNAVAILABLE, etc.).
  2: Request rejected before side effects (result outcome "REJECTED" or
     "CONFLICT" from submit, or CLI usage/JSON parsing errors).
  3: Environment error: an unexpected exception escaped, or an ExecutorError
     with code "PRODUCTION_GUARD" occurred.
"""

def _output_and_exit(data, exit_code):
    print(json.dumps(data, ensure_ascii=False, indent=1))
    return exit_code

def main():
    parser = argparse.ArgumentParser(description="Library Registrations Common Window CLI")
    parser.add_argument("--home", required=True, help="Window home directory")
    parser.add_argument("--store", required=True, help="Store root directory")
    parser.add_argument("--designated-store", required=True, help="Explicit designation of the target store root; must resolve to the same real path as --store")
    parser.add_argument("--code-dir", required=True, help="Library code directory")
    parser.add_argument("--env", default="window-production", help="Environment name")
    parser.add_argument("--allowed-root", action="append", default=[], help="Allowed root directory")

    subparsers = parser.add_subparsers(dest="command", required=True)

    # submit
    p_submit = subparsers.add_parser("submit")
    p_submit.add_argument("request_file", help="Path to request JSON file or '-' for stdin")

    # run
    p_run = subparsers.add_parser("run")
    p_run.add_argument("request_id", help="Request ID to run")

    # status
    p_status = subparsers.add_parser("status")
    p_status.add_argument("request_id", help="Request ID for status")

    # result
    p_result = subparsers.add_parser("result")
    p_result.add_argument("request_id", help="Request ID for result")

    # resume-report
    p_resume = subparsers.add_parser("resume-report")
    p_resume.add_argument("request_id", help="Request ID for resume report")

    # recover
    p_recover = subparsers.add_parser("recover")
    p_recover.add_argument("decision_file", help="Path to decision JSON file")

    # query
    p_query = subparsers.add_parser("query")
    p_query.add_argument("--record-id", required=True, help="Record ID to query")

    # continue
    p_continue = subparsers.add_parser("continue")
    p_continue.add_argument("--token", required=True, help="Token JSON string")

    try:
        args = parser.parse_args()
    except SystemExit:
        return 2

    try:
        executor = window_executor.WindowExecutor(args.store, args.code_dir, args.allowed_root or [], args.designated_store)
        core = window_core.WindowCore(args.home, executor, args.env)

        res = None

        if args.command == "submit":
            if args.request_file == "-":
                raw_data = sys.stdin.read()
            else:
                with open(args.request_file, "r", encoding="utf-8") as f:
                    raw_data = f.read()
            req_obj = json.loads(raw_data)
            res = core.submit(req_obj)
            if isinstance(res, dict) and res.get("outcome") in ("REJECTED", "CONFLICT"):
                return _output_and_exit(res, 2)

        elif args.command == "run":
            res = core.run(args.request_id)

        elif args.command == "status":
            res = core.status(args.request_id)

        elif args.command == "result":
            res = core.result(args.request_id)

        elif args.command == "resume-report":
            res = core.resume_report(args.request_id)

        elif args.command == "recover":
            with open(args.decision_file, "r", encoding="utf-8") as f:
                decision_obj = json.loads(f.read())
            res = core.recover(decision_obj)

        elif args.command == "query":
            res = core.query_record(args.record_id)

        elif args.command == "continue":
            token_obj = json.loads(args.token)
            res = core.continue_query(token_obj)

        if res is not None:
            return _output_and_exit(res, 0)
        return 0

    except json.JSONDecodeError as e:
        err_res = {"outcome": "REJECTED", "detail": f"Invalid JSON: {e}"}
        return _output_and_exit(err_res, 2)
    except Exception as e:
        err_code = getattr(e, "code", None)
        if err_code == "PRODUCTION_GUARD":
            env_res = {"outcome": "ENVIRONMENT_ERROR", "detail": str(e)}
            return _output_and_exit(env_res, 3)
        env_res = {"outcome": "ENVIRONMENT_ERROR", "detail": str(e)}
        return _output_and_exit(env_res, 3)

if __name__ == "__main__":
    sys.exit(main())