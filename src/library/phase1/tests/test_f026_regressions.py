"""F026 regression tests for the design-review audit.

Her one substantive new defect, encoded adversarially with her
exact sequence, plus the publication-boundary tests of F026-02:

  * F026-01: CURRENT and the high-water witness rolled back
    TOGETHER were accepted -- the two files agree with each
    other at the old point, and the surviving
    generation-000002 directory was dismissed as unpublished
    residue. Restore restored the old state, and an old-state
    publisher could publish its stale set as generation-000003
    while the witness's journal_seq stayed at 1. Publication
    is reordered (witness claims the generation BEFORE the
    rename to its final name; CURRENT last) and verification
    treats the generation directories as evidence: a
    final-named generation beyond the witness is a
    contradiction (StateCorruptedError), never residue, never
    adopted.
  * F026-02 boundary (1): a crash after the staged set is
    built, before the witness update, leaves the previous
    generation fully usable.
  * F026-02 boundary (2): a crash after the witness update,
    before the CURRENT update, fails closed on BOTH paths --
    split here into (2a) before the rename (the claimed
    generation has no final directory yet) and (2b) after the
    rename (covered by the CONTRACT CHANGED F024 crash tests,
    and by the human-recovery test below). At this boundary
    the old generation's files remain, but the old generation
    is NOT restorable.
  * F026-01 rule (iii): staging-named residue is reported
    (last_backup_residue / backup_residue) and never deleted
    automatically.
"""
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from revision_issuance import (StateCorruptedError as RevCorrupted,
                               StoredRevisionIssuer)
from revision_issuance import (_write_file_atomic
                               as _rev_write_file_atomic)
from ulid_issuance import (MonotonicULIDIssuer, StateCorruptedError,
                           ULIDRegistry)
from ulid_issuance import (_write_file_atomic
                           as _ulid_write_file_atomic)


def _anchor_of(directory, suffix):
    directory = Path(directory)
    return directory.parent / (directory.name + suffix)


def _read_json(path):
    with Path(path).open(encoding="utf-8") as f:
        return json.load(f)


def _high_water_of(backup_root):
    backup_root = Path(backup_root)
    return backup_root.parent / (
        backup_root.name + ".published-high-water.json")


def _boom():
    raise RuntimeError("injected crash")


# ------------------------------------------------------------- F026-01 --

class SimultaneousRollbackULIDTest(unittest.TestCase):
    """Her F026-01 repro, step for step, for the ULID registry."""

    def _two_generations(self, tmp):
        d = tmp / "live"
        root = tmp / "backup"
        registry = ULIDRegistry(d)
        issuer = MonotonicULIDIssuer(registry)
        first = issuer.issue()
        registry.create_backup(root)          # generation-000001
        # Her step 3: save CURRENT and the witness at the
        # generation-1 point.
        current_1 = (root / "CURRENT").read_bytes()
        witness_1 = _high_water_of(root).read_bytes()
        # The generation-1-era live state, for her follow-on
        # old-state publish.
        old_dir = tmp / "old-live"
        shutil.copytree(d, old_dir)
        shutil.copy2(_anchor_of(d, ".ulid-anchor.json"),
                     _anchor_of(old_dir, ".ulid-anchor.json"))
        second = issuer.issue()
        registry.create_backup(root)          # generation-000002
        return (registry, old_dir, root, current_1, witness_1,
                first, second)

    def _roll_back_both(self, root, current_1, witness_1):
        # Her step 4: roll BOTH files back to the saved point.
        # Step 5: generation-000002 is NOT deleted.
        (root / "CURRENT").write_bytes(current_1)
        _high_water_of(root).write_bytes(witness_1)
        self.assertTrue((root / "generation-000002").is_dir())

    def test_simultaneous_rollback_refuses_restore_into_fresh(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (registry, old_dir, root, current_1, witness_1,
             first, second) = self._two_generations(tmp)
            # Sanity: before the rollback, the latest restores.
            restored = ULIDRegistry.restore(tmp / "pre", root)
            self.assertTrue(restored.contains(second))
            self._roll_back_both(root, current_1, witness_1)
            # Her step 6: restore into a NEW destination is
            # refused -- generation-000002 under its final name
            # contradicts the rewound witness (rule (i)).
            with self.assertRaises(StateCorruptedError):
                ULIDRegistry.restore(tmp / "tgt", root)
            # Nothing was written into the target, and nothing
            # was auto-repaired: both files keep the rolled-back
            # bytes and the evidence directory survives.
            self.assertFalse(
                (tmp / "tgt" / "ulid_registry.json").exists())
            self.assertEqual((root / "CURRENT").read_bytes(),
                             current_1)
            self.assertEqual(_high_water_of(root).read_bytes(),
                             witness_1)
            self.assertTrue((root / "generation-000002").is_dir())
            # The refusal is stable across retries.
            with self.assertRaises(StateCorruptedError):
                ULIDRegistry.restore(tmp / "tgt2", root)

    def test_simultaneous_rollback_refuses_publish(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (registry, old_dir, root, current_1, witness_1,
             first, second) = self._two_generations(tmp)
            self._roll_back_both(root, current_1, witness_1)
            # Her follow-on: the OLD state tries to publish.
            # Pre-F026 this created generation-000003 holding
            # the stale set while the witness's journal_seq
            # stayed at 1. Now the publish is refused before
            # anything is placed.
            old_registry = ULIDRegistry(old_dir)
            with self.assertRaises(StateCorruptedError):
                old_registry.create_backup(root)
            self.assertFalse((root / "generation-000003").exists())
            # The live registry is refused too: the
            # contradiction precedes any publish decision.
            with self.assertRaises(StateCorruptedError):
                registry.create_backup(root)
            self.assertFalse((root / "generation-000003").exists())
            self.assertEqual((root / "CURRENT").read_bytes(),
                             current_1)
            self.assertEqual(_high_water_of(root).read_bytes(),
                             witness_1)
            self.assertEqual(
                _read_json(_high_water_of(root))["journal_seq"],
                1)


class SimultaneousRollbackRevisionTest(unittest.TestCase):
    """Her F026-01 repro for the revision issuer, mirrored."""

    def _two_generations(self, tmp):
        d = tmp / "live"
        root = tmp / "backup"
        issuer = StoredRevisionIssuer(d)
        self.assertEqual(issuer.issue("rec"), 1)
        issuer.create_backup(root)            # generation-000001
        current_1 = (root / "CURRENT").read_bytes()
        witness_1 = _high_water_of(root).read_bytes()
        old_dir = tmp / "old-live"
        shutil.copytree(d, old_dir)
        shutil.copy2(_anchor_of(d, ".revision-anchor.json"),
                     _anchor_of(old_dir, ".revision-anchor.json"))
        self.assertEqual(issuer.issue("rec"), 2)
        issuer.create_backup(root)            # generation-000002
        return issuer, old_dir, root, current_1, witness_1

    def _roll_back_both(self, root, current_1, witness_1):
        (root / "CURRENT").write_bytes(current_1)
        _high_water_of(root).write_bytes(witness_1)
        self.assertTrue((root / "generation-000002").is_dir())

    def test_simultaneous_rollback_refuses_restore_into_fresh(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            issuer, old_dir, root, current_1, witness_1 = \
                self._two_generations(tmp)
            restored = StoredRevisionIssuer.restore(
                tmp / "pre", root)
            self.assertEqual(restored.last_issued("rec"), 2)
            self._roll_back_both(root, current_1, witness_1)
            with self.assertRaises(RevCorrupted):
                StoredRevisionIssuer.restore(tmp / "tgt", root)
            self.assertFalse(
                (tmp / "tgt" / "revision_state.json").exists())
            self.assertEqual((root / "CURRENT").read_bytes(),
                             current_1)
            self.assertEqual(_high_water_of(root).read_bytes(),
                             witness_1)
            self.assertTrue((root / "generation-000002").is_dir())
            with self.assertRaises(RevCorrupted):
                StoredRevisionIssuer.restore(tmp / "tgt2", root)

    def test_simultaneous_rollback_refuses_publish(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            issuer, old_dir, root, current_1, witness_1 = \
                self._two_generations(tmp)
            self._roll_back_both(root, current_1, witness_1)
            old_issuer = StoredRevisionIssuer(old_dir)
            self.assertEqual(old_issuer.last_issued("rec"), 1)
            with self.assertRaises(RevCorrupted):
                old_issuer.create_backup(root)
            self.assertFalse((root / "generation-000003").exists())
            with self.assertRaises(RevCorrupted):
                issuer.create_backup(root)
            self.assertFalse((root / "generation-000003").exists())
            self.assertEqual((root / "CURRENT").read_bytes(),
                             current_1)
            self.assertEqual(_high_water_of(root).read_bytes(),
                             witness_1)
            self.assertEqual(
                _read_json(_high_water_of(root))["journal_seq"],
                1)


# ------------------------------------------------------------- F026-02 --

class PublicationBoundaryULIDTest(unittest.TestCase):
    """F026-02 boundaries (1) and (2a) for the ULID registry.
    Boundary (2b) is the CONTRACT CHANGED F024 crash test;
    boundary (3) is every normal publish in this suite."""

    def test_crash_before_witness_update_keeps_previous_usable(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            root = tmp / "backup"
            registry = ULIDRegistry(d)
            issuer = MonotonicULIDIssuer(registry)
            first = issuer.issue()
            registry.create_backup(root)      # generation-000001
            second = issuer.issue()
            # Boundary (1): crash after the staged set is built
            # and verified, before the witness update (the
            # _snapshot_hook seam is exactly that window).
            with self.assertRaises(RuntimeError):
                registry.create_backup(root, _snapshot_hook=_boom)
            # CURRENT and the witness still agree on
            # generation 1, and the old generation is usable.
            self.assertEqual(
                (root / "CURRENT").read_text(encoding="utf-8")
                .strip(), "generation-000001")
            self.assertEqual(
                _read_json(_high_water_of(root))
                ["generation_number"], 1)
            restored = ULIDRegistry.restore(tmp / "tgt", root)
            self.assertTrue(restored.contains(first))
            self.assertFalse(restored.contains(second))
            # And publication resumes normally, numbering from
            # the witness.
            registry.create_backup(root)
            self.assertEqual(
                (root / "CURRENT").read_text(encoding="utf-8")
                .strip(), "generation-000002")
            restored = ULIDRegistry.restore(tmp / "tgt2", root)
            self.assertTrue(restored.contains(second))

    def test_crash_after_witness_before_rename_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            root = tmp / "backup"
            registry = ULIDRegistry(d)
            issuer = MonotonicULIDIssuer(registry)
            first = issuer.issue()
            registry.create_backup(root)      # generation-000001
            second = issuer.issue()
            # Boundary (2a): crash after the witness update,
            # before the rename -- the witness claims
            # generation 2, which does not exist under its
            # final name yet, and CURRENT still names 1.
            with self.assertRaises(RuntimeError):
                registry.create_backup(root, _witness_hook=_boom)
            self.assertEqual(
                _read_json(_high_water_of(root))
                ["generation_number"], 2)
            self.assertFalse((root / "generation-000002").exists())
            self.assertEqual(
                (root / "CURRENT").read_text(encoding="utf-8")
                .strip(), "generation-000001")
            # Fail Closed on BOTH paths. The old generation's
            # files remain, but the old generation is NOT
            # restorable at this boundary.
            current_bytes = (root / "CURRENT").read_bytes()
            witness_bytes = _high_water_of(root).read_bytes()
            with self.assertRaises(StateCorruptedError):
                ULIDRegistry.restore(tmp / "tgt", root)
            with self.assertRaises(StateCorruptedError):
                registry.create_backup(root)
            # No auto-repair.
            self.assertEqual((root / "CURRENT").read_bytes(),
                             current_bytes)
            self.assertEqual(_high_water_of(root).read_bytes(),
                             witness_bytes)

    def test_human_recovery_completes_interrupted_publish(self):
        """Boundary (2b) resolved by the documented human
        procedure: verify the placed generation against the
        witness by hand, then flip CURRENT by hand.

        F027-02 alignment: the flip is performed by the
        DOCUMENTED METHOD ITSELF -- a temp file in the same
        directory, fsynced, renamed over CURRENT, and the
        root directory fsynced -- via the module's own
        _write_file_atomic, the very code path
        _publish_generation_locked uses to flip CURRENT.
        The pre-F027-02 test used a bare write_text(), which
        proved the logical recoverability but did not
        exercise the documented procedure; her audit asked
        for the procedure itself to be what is tested. The
        assertions after the flip are unchanged."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            root = tmp / "backup"
            registry = ULIDRegistry(d)
            issuer = MonotonicULIDIssuer(registry)
            first = issuer.issue()
            registry.create_backup(root)      # generation-000001
            second = issuer.issue()
            with self.assertRaises(RuntimeError):
                registry.create_backup(root, _publish_hook=_boom)
            # The interrupted state fails closed...
            with self.assertRaises(StateCorruptedError):
                ULIDRegistry.restore(tmp / "tgt", root)
            # ...until the operator verifies generation 2's
            # meta against the witness (registry, seq, tip all
            # equal) and flips CURRENT by hand, using the
            # documented temp-file + fsync + rename + root
            # fsync method (F027-02).
            hw = _read_json(_high_water_of(root))
            meta = _read_json(
                root / "generation-000002" / "backup_meta.json")
            self.assertEqual(hw["generation_number"], 2)
            self.assertEqual(hw["registry_id"],
                             meta["registry_id"])
            self.assertEqual(hw["journal_seq"], meta["generation"])
            self.assertEqual(hw["journal_tip"], meta["journal_tip"])
            _ulid_write_file_atomic(root, "CURRENT",
                                    "generation-000002\n")
            restored = ULIDRegistry.restore(tmp / "tgt", root)
            self.assertTrue(restored.contains(first))
            self.assertTrue(restored.contains(second))
            # Publication then proceeds from the witness.
            third = issuer.issue()
            registry.create_backup(root)
            self.assertEqual(
                (root / "CURRENT").read_text(encoding="utf-8")
                .strip(), "generation-000003")


class PublicationBoundaryRevisionTest(unittest.TestCase):
    """F026-02 boundaries (1) and (2a) for the revision
    issuer, mirrored."""

    def test_crash_before_witness_update_keeps_previous_usable(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            root = tmp / "backup"
            issuer = StoredRevisionIssuer(d)
            self.assertEqual(issuer.issue("rec"), 1)
            issuer.create_backup(root)        # generation-000001
            self.assertEqual(issuer.issue("rec"), 2)
            with self.assertRaises(RuntimeError):
                issuer.create_backup(root, _snapshot_hook=_boom)
            self.assertEqual(
                (root / "CURRENT").read_text(encoding="utf-8")
                .strip(), "generation-000001")
            self.assertEqual(
                _read_json(_high_water_of(root))
                ["generation_number"], 1)
            restored = StoredRevisionIssuer.restore(
                tmp / "tgt", root)
            self.assertEqual(restored.last_issued("rec"), 1)
            issuer.create_backup(root)
            self.assertEqual(
                (root / "CURRENT").read_text(encoding="utf-8")
                .strip(), "generation-000002")
            restored = StoredRevisionIssuer.restore(
                tmp / "tgt2", root)
            self.assertEqual(restored.last_issued("rec"), 2)

    def test_crash_after_witness_before_rename_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            root = tmp / "backup"
            issuer = StoredRevisionIssuer(d)
            self.assertEqual(issuer.issue("rec"), 1)
            issuer.create_backup(root)        # generation-000001
            self.assertEqual(issuer.issue("rec"), 2)
            with self.assertRaises(RuntimeError):
                issuer.create_backup(root, _witness_hook=_boom)
            self.assertEqual(
                _read_json(_high_water_of(root))
                ["generation_number"], 2)
            self.assertFalse((root / "generation-000002").exists())
            self.assertEqual(
                (root / "CURRENT").read_text(encoding="utf-8")
                .strip(), "generation-000001")
            current_bytes = (root / "CURRENT").read_bytes()
            witness_bytes = _high_water_of(root).read_bytes()
            with self.assertRaises(RevCorrupted):
                StoredRevisionIssuer.restore(tmp / "tgt", root)
            with self.assertRaises(RevCorrupted):
                issuer.create_backup(root)
            self.assertEqual((root / "CURRENT").read_bytes(),
                             current_bytes)
            self.assertEqual(_high_water_of(root).read_bytes(),
                             witness_bytes)

    def test_human_recovery_completes_interrupted_publish(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            root = tmp / "backup"
            issuer = StoredRevisionIssuer(d)
            self.assertEqual(issuer.issue("rec"), 1)
            issuer.create_backup(root)        # generation-000001
            self.assertEqual(issuer.issue("rec"), 2)
            with self.assertRaises(RuntimeError):
                issuer.create_backup(root, _publish_hook=_boom)
            with self.assertRaises(RevCorrupted):
                StoredRevisionIssuer.restore(tmp / "tgt", root)
            hw = _read_json(_high_water_of(root))
            meta = _read_json(
                root / "generation-000002" / "backup_meta.json")
            self.assertEqual(hw["generation_number"], 2)
            self.assertEqual(hw["registry_id"],
                             meta["registry_id"])
            self.assertEqual(hw["journal_seq"], meta["generation"])
            self.assertEqual(hw["journal_tip"], meta["journal_tip"])
            # F027-02: flip CURRENT by the documented method
            # itself (temp file in the same directory, fsync,
            # rename, root fsync) via the module's own atomic
            # writer -- not a bare write_text().
            _rev_write_file_atomic(root, "CURRENT",
                                   "generation-000002\n")
            restored = StoredRevisionIssuer.restore(
                tmp / "tgt", root)
            self.assertEqual(restored.last_issued("rec"), 2)
            self.assertEqual(issuer.issue("rec"), 3)
            issuer.create_backup(root)
            self.assertEqual(
                (root / "CURRENT").read_text(encoding="utf-8")
                .strip(), "generation-000003")


# ---------------------------------------------------- residue reporting --

class ResidueReportingULIDTest(unittest.TestCase):
    """F026-01 rule (iii): staging-named residue is reported,
    never deleted automatically, and never blocks a valid
    published generation."""

    def test_staging_residue_reported_and_never_deleted(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            root = tmp / "backup"
            registry = ULIDRegistry(d)
            issuer = MonotonicULIDIssuer(registry)
            kept = issuer.issue()
            registry.create_backup(root)
            # A crashed publish's staging directory, left next
            # to the root.
            fake = tmp / (".%s.backup-stage-424242-deadbeef"
                          % root.name)
            fake.mkdir()
            (fake / "partial.junk").write_text(
                "leftover", encoding="utf-8")
            # restore reports it on the returned instance and
            # still restores the published generation.
            restored = ULIDRegistry.restore(tmp / "tgt", root)
            self.assertTrue(restored.contains(kept))
            self.assertEqual(restored.backup_residue, [fake.name])
            self.assertTrue(fake.is_dir())  # not deleted
            # create_backup reports it on the publishing
            # instance and publishes normally.
            issuer.issue()
            registry.create_backup(root)
            self.assertEqual(registry.last_backup_residue,
                             [fake.name])
            self.assertTrue(fake.is_dir())  # still not deleted
            self.assertEqual(
                (root / "CURRENT").read_text(encoding="utf-8")
                .strip(), "generation-000002")


class ResidueReportingRevisionTest(unittest.TestCase):
    """F026-01 rule (iii) for the revision issuer, mirrored."""

    def test_staging_residue_reported_and_never_deleted(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            root = tmp / "backup"
            issuer = StoredRevisionIssuer(d)
            self.assertEqual(issuer.issue("rec"), 1)
            issuer.create_backup(root)
            fake = tmp / (".%s.backup-stage-424242-deadbeef"
                          % root.name)
            fake.mkdir()
            (fake / "partial.junk").write_text(
                "leftover", encoding="utf-8")
            restored = StoredRevisionIssuer.restore(
                tmp / "tgt", root)
            self.assertEqual(restored.last_issued("rec"), 1)
            self.assertEqual(restored.backup_residue, [fake.name])
            self.assertTrue(fake.is_dir())
            self.assertEqual(issuer.issue("rec"), 2)
            issuer.create_backup(root)
            self.assertEqual(issuer.last_backup_residue,
                             [fake.name])
            self.assertTrue(fake.is_dir())
            self.assertEqual(
                (root / "CURRENT").read_text(encoding="utf-8")
                .strip(), "generation-000002")


if __name__ == "__main__":
    unittest.main()
