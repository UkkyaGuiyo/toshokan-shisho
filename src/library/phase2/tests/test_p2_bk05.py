"""P2-BK-05: unbound staging residue after process death,
and the live-stage guarantee (plan section 2.6; F030-03).

Crash points (bk_child boundaries): stage_created,
stage_written, pre_witness. After each: the residue is
detected and REPORTED by the next restore and the next
create_backup, is never mistaken for a published
generation, is never used, and is never auto-deleted.

Live stage: while a publisher holds the destination lock
mid-publish (paused at the witness hook), a second
process's create_backup BLOCKS on the same lock instead of
scanning -- so a live stage is never reported as residue.
"""
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from p2util import PHASE1, child_json, run_bk_child  # noqa: E402


def _stages(root):
    return sorted(p.name for p in Path(root).iterdir()
                  if p.name.startswith(".backup-stage"))


def _gens(root):
    return sorted(p.name for p in Path(root).iterdir()
                  if p.name.startswith("generation-"))


class P2BK05ResidueTest(unittest.TestCase):
    def test_residue_reported_never_used_never_deleted(self):
        for boundary in ("stage_created", "stage_written",
                         "pre_witness"):
            with self.subTest(boundary=boundary):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp = Path(tmp)
                    src, root = tmp / "src", tmp / "backup"
                    proc = run_bk_child("setup", "ulid", src,
                                        root, 2, 1)
                    self.assertEqual(
                        child_json(proc)["result"], "ok")
                    proc = run_bk_child("publish_crash",
                                        "ulid", src, root,
                                        boundary)
                    self.assertEqual(proc.returncode, 97,
                                     proc.stderr[-500:])
                    stages = _stages(root)
                    self.assertEqual(len(stages), 1)
                    self.assertEqual(_gens(root),
                                     ["generation-000001"])
                    # Next restore: succeeds from the
                    # published generation AND reports the
                    # residue.
                    proc = run_bk_child("attempt_restore",
                                        "ulid", tmp / "tgt",
                                        root)
                    out = child_json(proc)
                    self.assertEqual(out["result"], "ok",
                                     out)
                    self.assertIn(stages[0], out["residue"])
                    # Next publish: succeeds AND reports the
                    # residue; the residue is still there
                    # afterwards (never auto-deleted).
                    proc = run_bk_child("attempt_publish",
                                        "ulid", src, root, 0)
                    out = child_json(proc)
                    self.assertEqual(out["result"], "ok",
                                     out)
                    self.assertIn(stages[0], out["residue"])
                    self.assertEqual(_stages(root), stages)
                    self.assertEqual(
                        _gens(root), ["generation-000001",
                                      "generation-000002"])


PUBLISHER = """
import os, sys, time
sys.path.insert(0, {p1!r})
import ulid_issuance as mod
from pathlib import Path

src, root, gate = sys.argv[1], sys.argv[2], sys.argv[3]
reg = mod.ULIDRegistry(src)
mod.MonotonicULIDIssuer(reg).issue()
def wait_gate():
    deadline = time.monotonic() + 60
    while not Path(gate).exists():
        if time.monotonic() > deadline:
            os._exit(98)
        time.sleep(0.05)
reg.create_backup(root, _witness_hook=wait_gate)
print("published")
"""


class P2BK05LiveStageTest(unittest.TestCase):
    def test_live_stage_blocks_scanner_not_misreported(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            src, root = tmp / "src", tmp / "backup"
            gate = tmp / "gate"
            proc = run_bk_child("setup", "ulid", src, root,
                                1, 1)
            self.assertEqual(child_json(proc)["result"],
                             "ok")
            code = PUBLISHER.format(p1=str(PHASE1))
            driver = ("import sys\nsys.argv = ['pub', %r, "
                      "%r, %r]\n%s"
                      % (str(src), str(root), str(gate), code))
            publisher = subprocess.Popen(
                [sys.executable, "-c", driver],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True)
            try:
                # Wait until the publisher's stage exists
                # (it is now mid-publish, holding the
                # destination lock, paused at the witness
                # hook).
                deadline = time.monotonic() + 30
                while not _stages(root):
                    if time.monotonic() > deadline:
                        self.fail("publisher never staged")
                    time.sleep(0.05)
                # A second process's publish (which scans
                # for residue under the same lock) must
                # BLOCK, not scan past the live stage.
                scanner = subprocess.Popen(
                    [sys.executable,
                     str(Path(__file__).parent / "bk_child.py"),
                     "attempt_publish", "ulid", str(src),
                     str(root), "0"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, text=True)
                time.sleep(2.5)
                self.assertIsNone(
                    scanner.poll(),
                    "scanner completed while the publisher "
                    "held the lock -- it must wait, so a "
                    "live stage is never scanned/reported")
                gate.touch()
                out, err = publisher.communicate(timeout=60)
                self.assertEqual(publisher.returncode, 0,
                                 err[-600:])
                out, err = scanner.communicate(timeout=60)
                self.assertEqual(scanner.returncode, 0,
                                 err[-600:])
                result = child_json(
                    type("P", (), {"stdout": out,
                                   "returncode": 0})())
                self.assertEqual(result["result"], "ok")
                # The publisher's stage became generation 2;
                # the scanner published generation 3. No
                # residue remains and none was misreported.
                self.assertEqual(_stages(root), [])
                self.assertEqual(_gens(root),
                                 ["generation-000001",
                                  "generation-000002",
                                  "generation-000003"])
            finally:
                if publisher.poll() is None:
                    gate.touch()
                    publisher.wait(timeout=60)


if __name__ == "__main__":
    unittest.main()
