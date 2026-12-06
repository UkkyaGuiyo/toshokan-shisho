"""P2-BK-06: directory identity changes mid-publish and
the held root FD (plan section 2.6; F030-05).

Injections (child processes, swap performed at the witness
hook -- after the probe, after the witness-hook point in
the publication sequence):
  root_swap   : the backup root directory is moved aside
                and an empty directory created at its path.
  parent_swap : the root's PARENT directory is moved aside
                and recreated empty.

Measured behavior asserted against the plan:
  * FD-held operations (probe, staging, placement rename,
    verification) act on the ORIGINAL directory: in
    root_swap the generation is placed in the moved-aside
    original root; nothing is placed in the swapped-in
    empty directory except the path-based CURRENT write,
    which is the documented path boundary (OPEN_ISSUES
    item 40 / F033-03, acknowledged by the external reviewer in review R54
    as a known limit, not a new nonconformity).
  * In parent_swap, publication refuses with
    StateRestoreError and NOTHING is written into the
    recreated parent.
  * Afterwards, operations through the path Fail Closed
    (no wrong data is ever served as correct).
"""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from p2util import PHASE1, child_json, run_bk_child  # noqa: E402

CHILD = """
import json, os, sys
sys.path.insert(0, {p1!r})
import ulid_issuance as mod
from pathlib import Path

mode = sys.argv[1]
src = Path(sys.argv[2])
root = Path(sys.argv[3])
reg = mod.ULIDRegistry(src)
issuer = mod.MonotonicULIDIssuer(reg)
issuer.issue()
reg.create_backup(root)
issuer.issue()
if mode == "root_swap":
    moved = root.parent / "backup-moved"
    def swap():
        os.rename(root, moved)
        root.mkdir()
else:
    moved = root.parent.parent / "parent-moved"
    def swap():
        os.rename(root.parent, moved)
        root.parent.mkdir()
try:
    reg.create_backup(root, _witness_hook=swap)
    result = "ok"
except Exception as exc:
    result = type(exc).__name__
print(json.dumps({{"result": result}}))
"""


def _run(mode, tmp):
    src = tmp / "src"
    if mode == "root_swap":
        root = tmp / "backup"
    else:
        root = tmp / "parent" / "backup"
    code = CHILD.format(p1=str(PHASE1))
    driver = ("import sys\nsys.argv = ['bk06', %r, %r, %r]"
              "\n%s" % (mode, str(src), str(root), code))
    proc = subprocess.run([sys.executable, "-c", driver],
                          capture_output=True, text=True,
                          timeout=120)
    assert proc.returncode == 0, proc.stderr[-1000:]
    import json
    return src, root, json.loads(proc.stdout.strip())


class P2BK06Test(unittest.TestCase):
    def test_root_swap(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            src, root, out = _run("root_swap", tmp)
            moved = tmp / "backup-moved"
            # Publication completed against the held FD:
            # the new generation is in the ORIGINAL
            # (moved-aside) directory.
            self.assertEqual(out["result"], "ok", out)
            self.assertEqual(
                sorted(p.name for p in moved.iterdir()
                       if p.name.startswith("generation-")),
                ["generation-000001", "generation-000002"])
            # The swapped-in directory received no
            # generation and no staging -- only the
            # path-based CURRENT write (documented
            # boundary, OPEN_ISSUES 40 / F033-03).
            self.assertEqual(
                sorted(p.name for p in root.iterdir()),
                ["CURRENT"])
            # The next operation through the path detects
            # the inconsistency and Fails Closed.
            proc = run_bk_child("attempt_restore", "ulid",
                                tmp / "tgt", root)
            self.assertNotEqual(child_json(proc)["result"],
                                "ok")

    def test_parent_swap(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            src, root, out = _run("parent_swap", tmp)
            moved_root = tmp / "parent-moved" / "backup"
            # Publication refused cleanly when the CURRENT
            # write's path vanished; the message names the
            # state (placed + witnessed, pointer unwritten).
            self.assertEqual(out["result"],
                             "StateRestoreError", out)
            # Nothing was written into the recreated
            # parent.
            self.assertEqual(
                list((tmp / "parent").iterdir()), [])
            # The original tree is intact in the moved
            # parent (both generations + CURRENT).
            self.assertEqual(
                sorted(p.name for p in moved_root.iterdir()
                       if p.name.startswith("generation-")),
                ["generation-000001", "generation-000002"])
            self.assertTrue(
                (moved_root / "CURRENT").exists())
            # Operations through the recreated (empty) path
            # Fail Closed; no wrong data is served.
            proc = run_bk_child("attempt_restore", "ulid",
                                tmp / "tgt", root)
            self.assertNotEqual(child_json(proc)["result"],
                                "ok")


if __name__ == "__main__":
    unittest.main()
