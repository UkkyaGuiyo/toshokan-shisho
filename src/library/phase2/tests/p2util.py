"""Shared helpers for the Phase 2 test suites.

Phase 2 differs from Phase 1 in that the properties under
test are OPERATIONAL: real processes, real process death
(os._exit / SIGKILL -- never an in-process exception, whose
finally-cleanup would hide exactly what is being tested),
real mounts, and restart recovery in a fresh process.
"""
import json
import subprocess
import sys
from pathlib import Path

LAB = Path(__file__).resolve().parent.parent.parent
PHASE1 = LAB / "phase1"
PHASE2 = LAB / "phase2"
TESTS = LAB / "phase2" / "tests"
BK_CHILD = TESTS / "bk_child.py"

TS = "2030-01-04T00:00:00+09:00"
TS2 = "2030-01-04T01:00:00+09:00"
TS3 = "2030-01-04T02:00:00+09:00"


def run_child(args, timeout=120, env_extra=None):
    """Run bk_child.py (or another script) in a fresh
    process; returns the CompletedProcess."""
    import os
    env = dict(os.environ)
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable] + [str(a) for a in args],
        capture_output=True, text=True, timeout=timeout,
        env=env)


def run_bk_child(*args, **kw):
    return run_child([BK_CHILD] + list(args), **kw)


def child_json(proc):
    """Parse the last JSON line of a child's stdout."""
    lines = [l for l in proc.stdout.splitlines()
             if l.strip().startswith("{")]
    if not lines:
        raise AssertionError(
            "child produced no JSON line; rc=%s stdout=%r "
            "stderr=%r" % (proc.returncode, proc.stdout[-500:],
                           proc.stderr[-1500:]))
    return json.loads(lines[-1])


def run_snippet(code, timeout=120):
    """Run an ad-hoc driver snippet with phase1+phase2 on
    sys.path (same convention as Phase 1's _run_driver)."""
    driver = ("import os, sys\nsys.path.insert(0, %r)\n"
              "sys.path.insert(0, %r)\n%s"
              % (str(PHASE1), str(PHASE2), code))
    return subprocess.run(
        [sys.executable, "-c", driver], capture_output=True,
        text=True, timeout=timeout)
