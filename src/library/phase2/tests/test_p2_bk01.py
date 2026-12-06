"""P2-BK-01: backup publication crash boundaries (1)(2a)
(2b)(3), simultaneous rollback (4), and tamper cases
(5)(6)(7) -- plan section 2.6, F026-02 split, F025-05
cases. (Case (8), mount configurations, lives in
test_p2_bk01_mounts.py.)

All publishes and crashes run in REAL child processes
(bk_child.py); os._exit(97) at the named boundary is a
genuine process death. Assertions then run restore /
create_backup in further fresh processes.
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from p2util import PHASE1, child_json, run_bk_child, run_snippet  # noqa: E402

CRASH_RC = 97


def _witness_path(root):
    return root.parent / (root.name + ".published-high-water.json")


def _gen_dirs(root):
    return sorted(p.name for p in root.iterdir()
                  if p.is_dir()
                  and p.name.startswith("generation-"))


def _stage_dirs(root):
    return sorted(p.name for p in root.iterdir()
                  if p.name.startswith(".backup-stage"))


def _setup_two_gens(kind, tmp):
    """Publish gen1, snapshot CURRENT+witness bytes, publish
    gen2. Returns (src, root, saved) where saved holds the
    gen1-era CURRENT/witness bytes."""
    src, root = tmp / "src", tmp / "backup"
    proc = run_bk_child("setup", kind, src, root, 2, 1)
    out = child_json(proc)
    assert out["result"] == "ok", out
    saved = {"CURRENT": (root / "CURRENT").read_bytes(),
             "witness": _witness_path(root).read_bytes()}
    proc = run_bk_child("publish", kind, src, root, 1)
    out = child_json(proc)
    assert out["result"] == "ok", out
    assert _gen_dirs(root) == ["generation-000001",
                               "generation-000002"]
    return src, root, saved


def _attempt_restore(kind, tmp, root):
    proc = run_bk_child("attempt_restore", kind,
                        tmp / "tgt", root)
    return child_json(proc)


def _attempt_publish(kind, src, root):
    proc = run_bk_child("attempt_publish", kind, src, root, 0)
    return child_json(proc)


# Manual recovery per the documented procedure (F027-02:
# the recovery itself must use the documented method --
# temp file + fsync + rename + root fsync via the module's
# own _write_file_atomic -- never a direct write_text).
RECOVERY_CHILD = """
import json, os, sys
sys.path.insert(0, {p1!r})
import {module} as mod
from pathlib import Path

root = Path(sys.argv[1])
mode = sys.argv[2]
witness = json.loads((root.parent /
    (root.name + ".published-high-water.json")).read_bytes())
number = witness["generation_number"]
gen_name = "generation-%06d" % number
if mode == "complete_placement":
    # Boundary (2a): staging remains. Verify the staged meta
    # against the witness BEFORE completing the placement.
    stages = [p for p in root.iterdir()
              if p.name.startswith(".backup-stage")]
    assert len(stages) == 1, stages
    meta = json.loads(
        (stages[0] / "backup_meta.json").read_bytes())
    assert meta["registry_id"] == witness["registry_id"], meta
    # The meta's "generation" field carries the journal seq.
    assert meta["generation"] == witness["journal_seq"], meta
    assert meta["journal_tip"] == witness["journal_tip"], meta
    os.rename(stages[0], root / gen_name)
    fd = os.open(root, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
elif mode == "advance_current":
    # Boundary (2b): the generation is placed. Verify its
    # meta against the witness before advancing CURRENT.
    meta = json.loads(
        (root / gen_name / "backup_meta.json").read_bytes())
    assert meta["generation"] == witness["journal_seq"], meta
    assert meta["journal_tip"] == witness["journal_tip"], meta
# Advance CURRENT by the documented atomic method.
mod._write_file_atomic(root, "CURRENT", gen_name + "\\n")
print(json.dumps({{"recovered": gen_name}}))
"""


def _recover(kind, root, mode):
    module = "ulid_issuance" if kind == "ulid" \
        else "revision_issuance"
    code = RECOVERY_CHILD.format(p1=str(PHASE1), module=module)
    driver = ("import sys\nsys.argv = ['rec', %r, %r]\n%s"
              % (str(root), mode, code))
    import subprocess
    proc = subprocess.run([sys.executable, "-c", driver],
                          capture_output=True, text=True,
                          timeout=60)
    assert proc.returncode == 0, proc.stderr[-1000:]
    return json.loads(proc.stdout.strip())


class BK01Mixin:
    kind = "ulid"

    def test_boundary1_crash_before_witness(self):
        """(1) Crash after staging build/verify, before the
        witness update: old generation stays reachable and
        restorable; staging residue is reported, not
        mistaken for a backup, not auto-deleted; the next
        publish proceeds on the witness's numbering."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            src, root, saved = _setup_two_gens(self.kind, tmp)
            proc = run_bk_child("publish_crash", self.kind,
                                src, root, "pre_witness")
            self.assertEqual(proc.returncode, CRASH_RC,
                             proc.stderr[-500:])
            # CURRENT still names gen2; restore works.
            self.assertEqual(
                (root / "CURRENT").read_text().strip(),
                "generation-000002")
            out = _attempt_restore(self.kind, tmp, root)
            self.assertEqual(out["result"], "ok", out)
            # Residue exists and is reported by the next
            # publish; it is not deleted automatically.
            stages = _stage_dirs(root)
            self.assertEqual(len(stages), 1)
            out = _attempt_publish(self.kind, src, root)
            self.assertEqual(out["result"], "ok", out)
            self.assertIn(stages[0], out["residue"])
            self.assertEqual(_stage_dirs(root), stages)
            self.assertIn("generation-000003", _gen_dirs(root))

    def test_boundary2a_crash_after_witness_before_rename(self):
        """(2a) Witness updated, rename not done: restore and
        create_backup both Fail Closed; no auto-repair;
        manual recovery = verify staged meta against the
        witness, complete the placement, advance CURRENT --
        after which the new generation restores."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            src, root, saved = _setup_two_gens(self.kind, tmp)
            proc = run_bk_child("publish_crash", self.kind,
                                src, root, "witness")
            self.assertEqual(proc.returncode, CRASH_RC,
                             proc.stderr[-500:])
            cur_before = (root / "CURRENT").read_bytes()
            wit_before = _witness_path(root).read_bytes()
            out = _attempt_restore(self.kind, tmp, root)
            self.assertEqual(out["result"],
                             "StateCorruptedError", out)
            out = _attempt_publish(self.kind, src, root)
            self.assertEqual(out["result"],
                             "StateCorruptedError", out)
            # No auto-repair of CURRENT or the witness.
            self.assertEqual((root / "CURRENT").read_bytes(),
                             cur_before)
            self.assertEqual(
                _witness_path(root).read_bytes(), wit_before)
            # The old generation's FILES remain but it is NOT
            # restorable in this state (boundary (2) rule).
            self.assertIn("generation-000002", _gen_dirs(root))
            # Manual recovery per the documented procedure.
            _recover(self.kind, root, "complete_placement")
            out = _attempt_restore(self.kind, tmp, root)
            self.assertEqual(out["result"], "ok", out)
            out = _attempt_publish(self.kind, src, root)
            self.assertEqual(out["result"], "ok", out)
            self.assertIn("generation-000004",
                          _gen_dirs(root))

    def test_boundary2b_crash_after_rename_before_current(self):
        """(2b) Generation placed, CURRENT not updated: same
        Fail Closed behavior; manual recovery = verify the
        placed generation's meta against the witness, then
        advance CURRENT by the documented atomic method."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            src, root, saved = _setup_two_gens(self.kind, tmp)
            proc = run_bk_child("publish_crash", self.kind,
                                src, root, "publish")
            self.assertEqual(proc.returncode, CRASH_RC,
                             proc.stderr[-500:])
            self.assertIn("generation-000003",
                          _gen_dirs(root))
            self.assertEqual(
                (root / "CURRENT").read_text().strip(),
                "generation-000002")
            out = _attempt_restore(self.kind, tmp, root)
            self.assertEqual(out["result"],
                             "StateCorruptedError", out)
            out = _attempt_publish(self.kind, src, root)
            self.assertEqual(out["result"],
                             "StateCorruptedError", out)
            _recover(self.kind, root, "advance_current")
            out = _attempt_restore(self.kind, tmp, root)
            self.assertEqual(out["result"], "ok", out)

    def test_boundary3_crash_after_current_update(self):
        """(3) Death after CURRENT is updated: the new
        generation is legitimately published and restorable;
        the old generation is retained untouched."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            src, root, saved = _setup_two_gens(self.kind, tmp)
            code = (
                "import os, sys\n"
                "sys.path.insert(0, %r)\n"
                "import %s as mod\n"
                "reg = %s\n"
                "reg.create_backup(sys.argv[1])\n"
                "os._exit(97)\n"
                % (str(PHASE1),
                   "ulid_issuance" if self.kind == "ulid"
                   else "revision_issuance",
                   "mod.ULIDRegistry(sys.argv[2])"
                   if self.kind == "ulid"
                   else "mod.StoredRevisionIssuer(sys.argv[2])"))
            import subprocess
            proc = subprocess.run(
                [sys.executable, "-c", code, str(root),
                 str(src)], capture_output=True, text=True,
                timeout=60)
            self.assertEqual(proc.returncode, CRASH_RC)
            self.assertEqual(_gen_dirs(root),
                             ["generation-000001",
                              "generation-000002",
                              "generation-000003"])
            self.assertEqual(
                (root / "CURRENT").read_text().strip(),
                "generation-000003")
            out = _attempt_restore(self.kind, tmp, root)
            self.assertEqual(out["result"], "ok", out)

    def test_boundary4_simultaneous_rollback(self):
        """(4) CURRENT + witness both rolled back to the
        gen1 point while gen2's directory remains: restore
        (incl. into a fresh destination) and create_backup
        both Fail Closed; the rolled-back state is not
        adopted; no new generation is created; neither file
        is auto-repaired."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            src, root, saved = _setup_two_gens(self.kind, tmp)
            (root / "CURRENT").write_bytes(saved["CURRENT"])
            _witness_path(root).write_bytes(saved["witness"])
            out = _attempt_restore(self.kind, tmp, root)
            self.assertEqual(out["result"],
                             "StateCorruptedError", out)
            out = _attempt_publish(self.kind, src, root)
            self.assertEqual(out["result"],
                             "StateCorruptedError", out)
            self.assertEqual(_gen_dirs(root),
                             ["generation-000001",
                              "generation-000002"])
            self.assertEqual((root / "CURRENT").read_bytes(),
                             saved["CURRENT"])
            self.assertEqual(
                _witness_path(root).read_bytes(),
                saved["witness"])

    def test_case5_current_only_rolled_back(self):
        """(5) CURRENT alone rewritten to gen1: both
        operations detect the witness contradiction, Fail
        Closed, no new generation, no auto-repair."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            src, root, saved = _setup_two_gens(self.kind, tmp)
            wit_before = _witness_path(root).read_bytes()
            (root / "CURRENT").write_bytes(saved["CURRENT"])
            out = _attempt_restore(self.kind, tmp, root)
            self.assertEqual(out["result"],
                             "StateCorruptedError", out)
            out = _attempt_publish(self.kind, src, root)
            self.assertEqual(out["result"],
                             "StateCorruptedError", out)
            self.assertEqual(_gen_dirs(root),
                             ["generation-000001",
                              "generation-000002"])
            self.assertEqual((root / "CURRENT").read_bytes(),
                             saved["CURRENT"])
            self.assertEqual(
                _witness_path(root).read_bytes(), wit_before)

    def test_case6_current_deleted(self):
        """(6) CURRENT deleted while generations and the
        witness remain: StateLostError, never treated as a
        first creation."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            src, root, saved = _setup_two_gens(self.kind, tmp)
            (root / "CURRENT").unlink()
            out = _attempt_restore(self.kind, tmp, root)
            self.assertEqual(out["result"], "StateLostError",
                             out)
            out = _attempt_publish(self.kind, src, root)
            self.assertEqual(out["result"], "StateLostError",
                             out)
            self.assertFalse((root / "CURRENT").exists())

    def test_case7_witness_deleted(self):
        """(7) High-water witness deleted while generations
        and CURRENT remain: StateLostError on both
        operations."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            src, root, saved = _setup_two_gens(self.kind, tmp)
            _witness_path(root).unlink()
            out = _attempt_restore(self.kind, tmp, root)
            self.assertEqual(out["result"], "StateLostError",
                             out)
            out = _attempt_publish(self.kind, src, root)
            self.assertEqual(out["result"], "StateLostError",
                             out)
            self.assertFalse(_witness_path(root).exists())


class BK01ULIDTest(BK01Mixin, unittest.TestCase):
    kind = "ulid"


class BK01RevisionTest(BK01Mixin, unittest.TestCase):
    kind = "revision"

    # The revision issuer runs the identical publication
    # contract; the full matrix above already runs for it
    # (same mixin). No subsetting: both issuers are held to
    # every boundary.
    pass


if __name__ == "__main__":
    unittest.main()
