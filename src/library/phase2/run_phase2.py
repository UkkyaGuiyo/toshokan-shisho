"""Phase 2 lab test runner.

Runs every Phase 2 suite, writes the full unittest log and
a machine-readable results summary into phase2/evidence/,
and prints per-suite counts. Exit code 0 iff all suites
pass (skips are reported, never silently counted as pass).

Usage: python3 run_phase2.py [--suite test_p2_bk01 ...]
"""
import json
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
TESTS = HERE / "tests"
EVIDENCE = HERE / "evidence"

SUITES = [
    "test_p2_r3_stored",
    "test_p2_r3_restore_residue",
    "test_p2_r4",
    "test_p2_queue",
    "test_p2_quarantine",
    "test_p2_bk01",
    "test_p2_bk01_mounts",
    "test_p2_bk02",
    "test_p2_bk03",
    "test_p2_bk04",
    "test_p2_bk05",
    "test_p2_bk06",
    "test_p2_d6d7",
    "test_p2_f057",
    "test_p2_f057_gatefix",
    "test_p2_f057_gatefix2",
    "test_p2_f057_gatefix3",
]


def main():
    selected = sys.argv[1:] or SUITES
    EVIDENCE.mkdir(exist_ok=True)
    stamp = datetime.now().astimezone().strftime("%Y%m%dT%H%M%S")
    summary = {"run_at": datetime.now().astimezone()
               .isoformat(),
               "suites": {}, "total": {"run": 0, "failures": 0,
                                       "errors": 0,
                                       "skipped": 0}}
    log_path = EVIDENCE / ("phase2_run_%s.log" % stamp)
    with open(log_path, "w", encoding="utf-8") as log:
        for suite in selected:
            t0 = time.time()
            proc = subprocess.run(
                [sys.executable, "-m", "unittest", suite,
                 "-v"], cwd=str(TESTS), capture_output=True,
                text=True, timeout=3600)
            log.write("=" * 70 + "\n%s\n" % suite)
            log.write(proc.stdout)
            log.write(proc.stderr)
            import re
            m = re.search(r"Ran (\d+) tests", proc.stderr)
            run = int(m.group(1)) if m else 0
            failures = len(re.findall(r"^FAIL:", proc.stderr,
                                      re.M))
            errors = len(re.findall(r"^ERROR:", proc.stderr,
                                    re.M))
            skipped = len(re.findall(r"skipped", proc.stderr))
            ok = proc.returncode == 0
            summary["suites"][suite] = {
                "run": run, "failures": failures,
                "errors": errors, "skipped": skipped,
                "ok": ok, "seconds": round(time.time() - t0, 1)}
            for k in ("run", "failures", "errors", "skipped"):
                summary["total"][k] += \
                    summary["suites"][suite][
                        {"run": "run", "failures": "failures",
                         "errors": "errors",
                         "skipped": "skipped"}[k]]
            print("%-28s run=%-4d fail=%d err=%d skip=%d "
                  "%s (%.0fs)"
                  % (suite, run, failures, errors, skipped,
                     "OK" if ok else "FAILED",
                     time.time() - t0))
    summary["all_ok"] = all(s["ok"] for s in
                            summary["suites"].values())
    out = EVIDENCE / ("phase2_results_%s.json" % stamp)
    out.write_text(json.dumps(summary, indent=1),
                   encoding="utf-8")
    print("log:", log_path)
    print("results:", out)
    print("TOTAL:", summary["total"], "all_ok:",
          summary["all_ok"])
    return 0 if summary["all_ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
