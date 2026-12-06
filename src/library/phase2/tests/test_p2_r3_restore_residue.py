"""P2-R3-05: restore crash residue detection (plan 1.2,
review R23 Q023-04; Phase 1 OPEN_ISSUES item 26 receptacle).

A child process runs Phase 1 restore() with os.replace /
_write_anchor patched to os._exit(97) at each commit
boundary:
  k=0    : staging fully written, no live file replaced yet
  k=1,2  : 1 / 2 of the 3 state files replaced, anchor not
           advanced
  anchor : all files replaced and the anchor advanced
           (restore effectively complete, staging remains)
A fresh process then runs phase2's startup verification
(restore_check.check_restore_residue) and the parent asserts
the five pass conditions of the plan.
"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from p2util import PHASE1, PHASE2, run_bk_child, run_snippet  # noqa: E402

CHILD_CRASH_RESTORE = """
import os, sys
sys.path.insert(0, {p1!r})
import {module} as mod

kind_cls = mod.{cls}
mode = sys.argv[1]          # "replace:<k>" or "anchor"
tgt, root = sys.argv[2], sys.argv[3]
if mode.startswith("replace:"):
    k = int(mode.split(":")[1])
    real_replace = os.replace
    count = {{"n": 0}}
    def dying_replace(src, dst, **kw):
        if ".restore-stage" in str(src):
            count["n"] += 1
            if count["n"] > k:
                os._exit(97)
        return real_replace(src, dst, **kw)
    os.replace = dying_replace
elif mode == "anchor":
    real_write_anchor = kind_cls._write_anchor
    def write_anchor_then_die(self, state):
        real_write_anchor(self, state)
        os._exit(97)
    kind_cls._write_anchor = write_anchor_then_die
kind_cls.restore(tgt, root)
print("no-crash")
"""


def _setup(kind, tmp):
    """Create a source registry + one published backup.
    Returns (root, issued_probe_value)."""
    src = tmp / "src"
    root = tmp / "backup"
    proc = run_bk_child("setup", kind, src, root, 2, 1)
    import json
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["result"] == "ok", out
    return root, out["issued"]


class RestoreResidueMixin:
    kind = None
    module = None
    cls = None

    def _check(self, tmp, tgt):
        sys.path.insert(0, str(PHASE1))
        sys.path.insert(0, str(PHASE2))
        import importlib
        mod = importlib.import_module(self.module)
        cls = getattr(mod, self.cls)
        from restore_check import check_restore_residue
        if self.kind == "ulid":
            anchor = tmp / "tgt.ulid-anchor.json"
            probe = lambda inst: inst.contains(  # noqa
                self._issued[0])
        else:
            anchor = tmp / "tgt.revision-anchor.json"
            probe = lambda inst: (  # noqa
                inst.last_issued("rec-0") == 1)
        return check_restore_residue(cls, tgt, anchor,
                                     probe=probe)

    def _crash(self, tmp, root, mode):
        code = CHILD_CRASH_RESTORE.format(
            p1=str(PHASE1), module=self.module, cls=self.cls)
        driver = ("import sys\nsys.argv = ['crash', %r, %r, "
                  "%r]\n%s" % (mode, str(tmp / "tgt"),
                               str(root), code))
        import subprocess
        proc = subprocess.run(
            [sys.executable, "-c", driver], capture_output=True,
            text=True, timeout=60)
        self.assertEqual(proc.returncode, 97,
                         proc.stderr[-800:])

    def test_boundaries(self):
        cases = [
            ("replace:0", "recoverable"),
            ("replace:1", "unrecoverable"),
            ("replace:2", "unrecoverable"),
            ("anchor", "recoverable"),
        ]
        for mode, expected_class in cases:
            with self.subTest(mode=mode):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp = Path(tmp)
                    root, self._issued = _setup(self.kind, tmp)
                    self._crash(tmp, root, mode)
                    report = self._check(tmp, tmp / "tgt")
                    # (1) residue detected and reported
                    self.assertEqual(len(report["residue"]), 1,
                                     report)
                    self.assertTrue(
                        report["residue"][0].startswith(
                            ".restore-stage-"))
                    # (2) residue is not a state file name
                    self.assertNotIn(
                        report["residue"][0],
                        ("ulid_registry.json",
                         "revision_state.json"))
                    # (4) residue NOT auto-deleted
                    self.assertTrue(
                        report["residue_still_present"])
                    # (3)+(5) classification & Fail Closed
                    self.assertEqual(
                        report["classification"],
                        expected_class, report)
                    if expected_class == "unrecoverable":
                        self.assertFalse(report["verifies"])
                        self.assertIsNotNone(report["error"])
                    else:
                        self.assertTrue(report["verifies"],
                                        report)


class RestoreResidueULIDTest(RestoreResidueMixin,
                              unittest.TestCase):
    kind = "ulid"
    module = "ulid_issuance"
    cls = "ULIDRegistry"


class RestoreResidueRevisionTest(RestoreResidueMixin,
                                 unittest.TestCase):
    kind = "revision"
    module = "revision_issuance"
    cls = "StoredRevisionIssuer"


if __name__ == "__main__":
    unittest.main()
