"""P2-BK-03: non-regular files, links and corruption are
refused on every backup input (plan section 2.6; F030-02).

Matrix (each cell is a real child process, bk03_child.py):
  slots : CURRENT, witness, journal, snapshot, marker,
          meta, generation directory
  forms : FIFO, symlink (to another valid file), broken
          symlink, directory-in-place-of-file, file-in-
          place-of-directory (gendir), oversize (journal)
  ops   : restore (all cells), create_backup (spot cells)
Pass: the operation refuses inside the documented exception
taxonomy, promptly (a FIFO must never block -- the child
has a hard timeout and elapsed is asserted), and a refused
restore writes no state files to the destination.
"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from p2util import TESTS, child_json, run_child  # noqa: E402

BK03 = TESTS / "bk03_child.py"
TAXONOMY = ("StateCorruptedError", "StateLostError",
            "StateRestoreError")

RESTORE_CELLS = []
for slot in ("CURRENT", "witness", "journal", "snapshot",
             "marker", "meta"):
    for form in ("fifo", "symlink", "brokenlink",
                 "directory"):
        RESTORE_CELLS.append((slot, form))
RESTORE_CELLS += [("gendir", "symlink"), ("gendir", "file"),
                  ("journal", "oversize")]
PUBLISH_CELLS = [(slot, form)
                 for slot in ("CURRENT", "witness", "journal",
                              "meta")
                 for form in ("fifo", "symlink",
                              "brokenlink")]


def _run_cell(slot, form, op):
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp) / "w"
        work.mkdir()
        proc = run_child([BK03, slot, form, op, work],
                         timeout=60)
        return child_json(proc)


class P2BK03RestoreTest(unittest.TestCase):
    def test_restore_matrix(self):
        for slot, form in RESTORE_CELLS:
            with self.subTest(slot=slot, form=form):
                out = _run_cell(slot, form, "restore")
                self.assertIn(out["result"], TAXONOMY, out)
                self.assertLess(out["elapsed"], 20.0, out)
                self.assertEqual(out["target_state_files"],
                                 [], out)


class P2BK03PublishTest(unittest.TestCase):
    def test_publish_matrix(self):
        for slot, form in PUBLISH_CELLS:
            with self.subTest(slot=slot, form=form):
                out = _run_cell(slot, form, "publish")
                self.assertIn(out["result"], TAXONOMY, out)
                self.assertLess(out["elapsed"], 20.0, out)


if __name__ == "__main__":
    unittest.main()
