"""Librarian L1 CLI. Stdlib only; no network access.

Commands:
  consult      Run one consultation: --request plus either scripted
               --answers (comma list: yes,no,unknown,value:<v>) or
               --interactive for a stdin dialogue.
  related      Print the records related to one record_id (LIB-L2).
  verify-rules Validate the rule base file shape.

The index is an INPUT to this package: it is produced by the
operator's own indexer in the documented 1.0-g1 format (see
docs/GUIDE and samples/sample_index_g1.json). Nothing is written
outside the --session-log path given here.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from consult_engine import Consultation, RuleBase, enforce_response_cap  # noqa: E402


def emit(obj):
    """Emit one result in the FINAL serialized form (review R85 F03).

    The engine measures the response cap on compact
    json.dumps(ensure_ascii=False); the CLI therefore emits exactly
    that form (no indent) and routes every payload -- including
    error paths -- through enforce_response_cap first, so the cap
    holds for the bytes actually sent, on every path.
    """
    print(json.dumps(enforce_response_cap(obj), ensure_ascii=False))

WORK = Path(__file__).resolve().parent
PACKAGE_ROOT = WORK.parents[1]
SAMPLE_INDEX = PACKAGE_ROOT / "samples" / "sample_index_g1.json"


def load_index(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def parse_answers(text):
    out = []
    for token in (text or "").split(","):
        token = token.strip()
        if not token:
            continue
        if token.startswith("value:"):
            out.append({"value": token[len("value:"):]})
        else:
            out.append(token)
    return out


def consult(args):
    rules = RuleBase.load(args.rules)
    try:
        index = load_index(args.index)
    except (OSError, ValueError) as exc:
        # An unreadable index is UNAVAILABLE (R10), not a hard failure:
        # no matching was performed, which differs from NOT_FOUND.
        emit({"outcome": "COMPLETE",
              "search_status": "UNAVAILABLE",
              "dialog_state": None, "status": "UNAVAILABLE",
              "note": "索引が読めないため、照合自体が成立しなかった",
              "reason": str(exc)})
        return 0
    session = Consultation(
        index, args.request, rules,
        session_log=args.session_log,
        relations=_load_relations(args),
        test_only=args.test_only,
        unavailable_sources=[s.strip() for s in
                             (args.unavailable_sources or "").split(",")
                             if s.strip()])
    if args.interactive:
        current = session.result or session._current()
        while current and current["status"] == "QUESTION":
            q = current["question"]
            emit(current)
            raw = input("%s？ [yes/no/unknown/value:<値>] " % q["text"]).strip()
            if raw.startswith("value:"):
                current = session.answer({"value": raw[len("value:"):]})
            else:
                current = session.answer(raw)
        emit(session.result)
        return 0 if session.result else 2
    result = session.run(parse_answers(args.answers))
    emit(result)
    return 0


def _load_relations(args):
    """Optional LIB-L2 relation base for a command (None when absent)."""
    path = getattr(args, "relations", None)
    if not path:
        return None
    from relations import RelationBase
    return RelationBase.load(path)


def related(args):
    """LIB-L2: print the records related to one record_id."""
    from relations import related_records, validate_relations
    try:
        index = load_index(args.index)
    except (OSError, ValueError) as exc:
        emit({"outcome": "COMPLETE", "search_status": "UNAVAILABLE",
              "dialog_state": None, "status": "UNAVAILABLE",
              "note": "索引が読めないため、照合自体が成立しなかった",
              "reason": str(exc)})
        return 0
    base = _load_relations(args)
    problems = validate_relations(base, index)
    entries, total = related_records(base, index, args.record_id,
                                     depth=args.depth)
    emit({"outcome": "COMPLETE", "record_id": args.record_id,
          "related": entries, "related_total": total,
          "relation_problems": problems,
          "truncated": total > len(entries)})
    return 0


def main(argv=None):
    # F-RT3-01 (red-team gate, 2030-01-04): allow_abbrev=False on the
    # main parser AND every subparser (subparsers do not inherit it).
    # With argparse's default prefix matching, abbreviated tokens
    # such as --t / --tes / --test silently enabled --test-only and
    # let the formal entrance accept a simple index; only the full
    # --test-only token may enable test-only mode.
    p = argparse.ArgumentParser(description="Librarian L1 (arrival layer)",
                                allow_abbrev=False)
    sub = p.add_subparsers(dest="command", required=True)

    c = sub.add_parser("consult", allow_abbrev=False)
    c.add_argument("--index", default=str(SAMPLE_INDEX))
    c.add_argument("--rules", default=str(WORK / "rules_v1.json"))
    c.add_argument("--request", required=True)
    c.add_argument("--answers", default="")
    c.add_argument("--interactive", action="store_true")
    c.add_argument("--session-log")
    c.add_argument("--relations")
    # review R03 F05(A): the CLI is the formal entrance and accepts only
    # the supported formal schema by default. --test-only is the
    # explicit unit-test mode for simple indexes; never use it
    # against a production index.
    c.add_argument("--test-only", action="store_true",
                   help="unit-test mode: accept a simple (non-formal) index")
    # review R03 F05(B): unavailable_sources is a query-time external
    # argument (G2-style), comma-separated source system names.
    c.add_argument("--unavailable-sources", default="",
                   help="comma-separated source systems currently "
                        "unavailable (external argument, not an index field)")

    r = sub.add_parser("related", allow_abbrev=False)
    r.add_argument("--index", default=str(SAMPLE_INDEX))
    r.add_argument("--relations", required=True)
    r.add_argument("--record-id", required=True)
    r.add_argument("--depth", type=int, default=1)

    v = sub.add_parser("verify-rules", allow_abbrev=False)
    v.add_argument("--rules", default=str(WORK / "rules_v1.json"))

    args = p.parse_args(argv)
    try:
        if args.command == "verify-rules":
            rules = RuleBase.load(args.rules)
            print(json.dumps({"outcome": "COMPLETE", "version": rules.version,
                              "axes": rules.axis_priority,
                              "seed_rules": len(rules.seed_rules)},
                             ensure_ascii=False))
            return 0
        if args.command == "related":
            return related(args)
        return consult(args)
    except (ValueError, TypeError, KeyError, OSError) as exc:
        # review R85 F03: the exception path also goes through the cap and
        # is emitted in the same final serialized form.
        emit({"outcome": "BLOCKED", "error": str(exc)})
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
