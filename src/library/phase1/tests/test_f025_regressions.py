"""F025 regression tests for the design-review audit.

Her three new reproduced defects, encoded adversarially with her
exact sequences:

  * F025-01: the F024 initialization-intent license was
    forgeable -- roll the journal and snapshot back to genesis,
    delete the anchor, retro-fit a formally valid intent naming
    the same registry_id, and a fresh instance adopted the
    genesis state as a new initialization (anchor re-created at
    seq 0). The intent mechanism is REMOVED: any state with
    journal/marker evidence but no anchor is StateLostError,
    a crashed first initialization included; recovery is the
    documented human-confirmation procedure only.
  * F025-02: CURRENT was the sole proof of backup freshness --
    roll CURRENT back to an older generation (or delete it) and
    an old-state publisher could publish its stale set as a new
    generation, and restore() into a fresh destination accepted
    the rolled-back generation as the latest backup. Publication
    now maintains an independent HIGH-WATER RECORD outside the
    backup root; CURRENT is believed only when the witness
    agrees, the next generation number comes from the witness,
    and every contradiction fails closed with no auto-repair.
  * F025-03: creating a fresh backup root never fsynced the
    root's PARENT on the success path, so the root's own
    directory entry was not durable. Directory creation on the
    persistence paths (backup root and its parent chain,
    restore destination, state directory) now fsyncs every
    newly created level's parent, verified here by recording
    the actual fsync calls.
"""
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from revision_issuance import (StateCorruptedError as RevCorrupted,
                               StateLostError as RevLost,
                               StoredRevisionIssuer)
from ulid_issuance import (MonotonicULIDIssuer, StateCorruptedError,
                           StateLostError, ULIDRegistry)


def _anchor_of(directory, suffix):
    directory = Path(directory)
    return directory.parent / (directory.name + suffix)


def _intent_of(directory, suffix):
    anchor = _anchor_of(directory, suffix)
    return anchor.with_name(anchor.name + ".intent.json")


def _write_intent(directory, suffix, kind, registry_id):
    intent = _intent_of(directory, suffix)
    intent.write_text(json.dumps(
        {"format": "issuance-intent/1", "kind": kind,
         "registry_id": registry_id,
         "created_at": "2030-01-04T00:00:00+09:00"}),
        encoding="utf-8")
    return intent


def _read_json(path):
    with Path(path).open(encoding="utf-8") as f:
        return json.load(f)


def _high_water_of(backup_root):
    backup_root = Path(backup_root)
    return backup_root.parent / (
        backup_root.name + ".published-high-water.json")


def _record_fsyncs():
    """Patch os.fsync, recording the path behind every fd.

    Returns (calls, patcher): start the patcher, run the code
    under test, stop it, and inspect calls -- a list of path
    strings in call order (None when a path cannot be resolved).
    """
    real_fsync = os.fsync
    calls = []

    def recording(fd):
        try:
            calls.append(os.readlink("/proc/self/fd/%d" % fd))
        except OSError:
            calls.append(None)
        return real_fsync(fd)

    return calls, mock.patch.object(os, "fsync", recording)


def _real(path):
    return os.path.realpath(str(path))


# ------------------------------------------------------------- F025-01 --

class RetrofittedIntentULIDTest(unittest.TestCase):
    """Her F025-01 repro, step for step, for the ULID registry."""

    def test_rollback_plus_retrofitted_intent_is_state_lost(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            registry = ULIDRegistry(d)
            issuer = MonotonicULIDIssuer(registry)
            # Genesis state set, saved before any issuance.
            journal_g = (d / "ulid_registry.journal.jsonl") \
                .read_bytes()
            state_g = (d / "ulid_registry.json").read_bytes()
            # Step 2: issue one ID.
            issuer.issue()
            anchor_path = _anchor_of(d, ".ulid-anchor.json")
            registry_id = _read_json(anchor_path)["registry_id"]
            # Step 4: delete the anchor. Step 5: roll journal +
            # snapshot back to genesis.
            anchor_path.unlink()
            (d / "ulid_registry.journal.jsonl").write_bytes(
                journal_g)
            (d / "ulid_registry.json").write_bytes(state_g)
            # Step 6: retro-fit a formally valid intent naming
            # the same registry_id.
            intent = _write_intent(d, ".ulid-anchor.json",
                                   "ulid-registry", registry_id)
            # Step 7: a fresh instance must NOT adopt the genesis
            # state as a new initialization.
            with self.assertRaises(StateLostError):
                ULIDRegistry(d)
            # No anchor was re-created, the intent was never
            # consumed, and the refusal is stable across retries.
            self.assertFalse(anchor_path.exists())
            self.assertTrue(intent.exists())
            with self.assertRaises(StateLostError):
                ULIDRegistry(d)
            self.assertFalse(anchor_path.exists())


class RetrofittedIntentRevisionTest(unittest.TestCase):
    """Her F025-01 repro for the revision issuer, mirrored."""

    def test_rollback_plus_retrofitted_intent_is_state_lost(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            issuer = StoredRevisionIssuer(d)
            journal_g = (d / "revision_state.journal.jsonl") \
                .read_bytes()
            state_g = (d / "revision_state.json").read_bytes()
            self.assertEqual(issuer.issue("record-A"), 1)
            anchor_path = _anchor_of(d, ".revision-anchor.json")
            registry_id = _read_json(anchor_path)["registry_id"]
            anchor_path.unlink()
            (d / "revision_state.journal.jsonl").write_bytes(
                journal_g)
            (d / "revision_state.json").write_bytes(state_g)
            intent = _write_intent(d, ".revision-anchor.json",
                                   "revision-state", registry_id)
            with self.assertRaises(RevLost):
                StoredRevisionIssuer(d)
            self.assertFalse(anchor_path.exists())
            self.assertTrue(intent.exists())
            with self.assertRaises(RevLost):
                StoredRevisionIssuer(d)
            self.assertFalse(anchor_path.exists())


# ------------------------------------------------------------- F025-02 --

class CurrentRollbackULIDTest(unittest.TestCase):
    """Her F025-02 repro for the ULID registry."""

    def _two_generations(self, tmp):
        d = tmp / "live"
        root = tmp / "backup"
        registry = ULIDRegistry(d)
        issuer = MonotonicULIDIssuer(registry)
        first = issuer.issue()
        registry.create_backup(root)          # generation-000001
        # Save the rev-1 state set (her step 3's old registry).
        old_dir = tmp / "old-live"
        shutil.copytree(d, old_dir)
        shutil.copy2(_anchor_of(d, ".ulid-anchor.json"),
                     _anchor_of(old_dir, ".ulid-anchor.json"))
        second = issuer.issue()
        registry.create_backup(root)          # generation-000002
        return registry, old_dir, root, first, second

    def test_rolled_back_current_refuses_restore_into_fresh(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            registry, old_dir, root, first, second = \
                self._two_generations(tmp)
            # Step 4: roll CURRENT back to generation-000001.
            (root / "CURRENT").write_text(
                "generation-000001\n", encoding="utf-8")
            # Restore into a FRESH destination is refused: the
            # witness proves generation-000002 was published.
            with self.assertRaises(StateCorruptedError):
                ULIDRegistry.restore(tmp / "tgt", root)
            # Nothing was auto-repaired.
            self.assertEqual(
                (root / "CURRENT").read_text(encoding="utf-8")
                .strip(), "generation-000001")
            self.assertEqual(
                _read_json(_high_water_of(root))
                ["generation_number"], 2)

    def test_rolled_back_current_refuses_stale_publish(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            registry, old_dir, root, first, second = \
                self._two_generations(tmp)
            (root / "CURRENT").write_text(
                "generation-000001\n", encoding="utf-8")
            # Step 5: the OLD state (rev-1) tries to publish its
            # stale set as a new backup -- refused, and no
            # generation-000003 appears.
            old_registry = ULIDRegistry(old_dir)
            with self.assertRaises(StateCorruptedError):
                old_registry.create_backup(root)
            self.assertFalse((root / "generation-000003").exists())
            # The live registry is refused too: the contradiction
            # precedes any publish decision.
            with self.assertRaises(StateCorruptedError):
                registry.create_backup(root)
            self.assertFalse((root / "generation-000003").exists())

    def test_current_deleted_with_generations_is_state_lost(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            registry, old_dir, root, first, second = \
                self._two_generations(tmp)
            (root / "CURRENT").unlink()
            with self.assertRaises(StateLostError):
                ULIDRegistry.restore(tmp / "tgt", root)
            with self.assertRaises(StateLostError):
                registry.create_backup(root)

    def test_high_water_deleted_is_state_lost(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            registry, old_dir, root, first, second = \
                self._two_generations(tmp)
            _high_water_of(root).unlink()
            # Whether the generations are unpublished residue or
            # a rolled-back pointer's victims cannot be
            # distinguished -- neither is guessed at.
            with self.assertRaises(StateLostError):
                ULIDRegistry.restore(tmp / "tgt", root)
            with self.assertRaises(StateLostError):
                registry.create_backup(root)

    def test_high_water_record_matches_publication(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            registry, old_dir, root, first, second = \
                self._two_generations(tmp)
            hw = _read_json(_high_water_of(root))
            meta2 = _read_json(
                root / "generation-000002" / "backup_meta.json")
            # CONTRACT CHANGED (F032): the witness format was
            # bumped /1 -> /2 to bind components_sha256 (the
            # digest of the generation's four component byte
            # strings) into the record -- gate finding
            # F-RT2-01's stronger form, so an at-rest
            # divergence of a published generation (a
            # created_at-only meta edit included) is
            # detectable on every load path. Old expectation:
            # "issuance-backup-high-water/1". New expectation:
            # "issuance-backup-high-water/2". Every other
            # assertion in this test is unchanged.
            self.assertEqual(hw["format"],
                             "issuance-backup-high-water/2")
            self.assertEqual(hw["kind"], "ulid-registry")
            self.assertEqual(hw["registry_id"],
                             meta2["registry_id"])
            self.assertEqual(hw["generation_number"], 2)
            self.assertEqual(hw["journal_seq"], meta2["generation"])
            self.assertEqual(hw["journal_tip"],
                             meta2["journal_tip"])
            # The witnessed latest restores and continues.
            restored = ULIDRegistry.restore(tmp / "tgt", root)
            self.assertTrue(restored.contains(second))
            # The next publication numbers from the witness.
            third = MonotonicULIDIssuer(registry).issue()
            registry.create_backup(root)
            self.assertEqual(
                (root / "CURRENT").read_text(encoding="utf-8")
                .strip(), "generation-000003")
            self.assertEqual(
                _read_json(_high_water_of(root))
                ["generation_number"], 3)


class CurrentRollbackRevisionTest(unittest.TestCase):
    """Her F025-02 repro for the revision issuer, mirrored."""

    def _two_generations(self, tmp):
        d = tmp / "live"
        root = tmp / "backup"
        issuer = StoredRevisionIssuer(d)
        self.assertEqual(issuer.issue("rec"), 1)
        issuer.create_backup(root)            # generation-000001
        old_dir = tmp / "old-live"
        shutil.copytree(d, old_dir)
        shutil.copy2(_anchor_of(d, ".revision-anchor.json"),
                     _anchor_of(old_dir, ".revision-anchor.json"))
        self.assertEqual(issuer.issue("rec"), 2)
        issuer.create_backup(root)            # generation-000002
        return issuer, old_dir, root

    def test_rolled_back_current_refuses_restore_into_fresh(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            issuer, old_dir, root = self._two_generations(tmp)
            (root / "CURRENT").write_text(
                "generation-000001\n", encoding="utf-8")
            with self.assertRaises(RevCorrupted):
                StoredRevisionIssuer.restore(tmp / "tgt", root)
            self.assertEqual(
                (root / "CURRENT").read_text(encoding="utf-8")
                .strip(), "generation-000001")
            self.assertEqual(
                _read_json(_high_water_of(root))
                ["generation_number"], 2)

    def test_rolled_back_current_refuses_stale_publish(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            issuer, old_dir, root = self._two_generations(tmp)
            (root / "CURRENT").write_text(
                "generation-000001\n", encoding="utf-8")
            old_issuer = StoredRevisionIssuer(old_dir)
            self.assertEqual(old_issuer.last_issued("rec"), 1)
            with self.assertRaises(RevCorrupted):
                old_issuer.create_backup(root)
            self.assertFalse((root / "generation-000003").exists())
            with self.assertRaises(RevCorrupted):
                issuer.create_backup(root)
            self.assertFalse((root / "generation-000003").exists())

    def test_current_deleted_with_generations_is_state_lost(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            issuer, old_dir, root = self._two_generations(tmp)
            (root / "CURRENT").unlink()
            with self.assertRaises(RevLost):
                StoredRevisionIssuer.restore(tmp / "tgt", root)
            with self.assertRaises(RevLost):
                issuer.create_backup(root)

    def test_high_water_deleted_is_state_lost(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            issuer, old_dir, root = self._two_generations(tmp)
            _high_water_of(root).unlink()
            with self.assertRaises(RevLost):
                StoredRevisionIssuer.restore(tmp / "tgt", root)
            with self.assertRaises(RevLost):
                issuer.create_backup(root)

    def test_high_water_record_matches_publication(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            issuer, old_dir, root = self._two_generations(tmp)
            hw = _read_json(_high_water_of(root))
            meta2 = _read_json(
                root / "generation-000002" / "backup_meta.json")
            self.assertEqual(hw["kind"], "revision-state")
            self.assertEqual(hw["registry_id"],
                             meta2["registry_id"])
            self.assertEqual(hw["generation_number"], 2)
            self.assertEqual(hw["journal_seq"], meta2["generation"])
            self.assertEqual(hw["journal_tip"],
                             meta2["journal_tip"])
            restored = StoredRevisionIssuer.restore(
                tmp / "tgt", root)
            self.assertEqual(restored.last_issued("rec"), 2)
            self.assertEqual(issuer.issue("rec"), 3)
            issuer.create_backup(root)
            self.assertEqual(
                (root / "CURRENT").read_text(encoding="utf-8")
                .strip(), "generation-000003")
            self.assertEqual(
                _read_json(_high_water_of(root))
                ["generation_number"], 3)


# ------------------------------------------------------------- F025-03 --

class DirectoryCreationFsyncTest(unittest.TestCase):
    """Her F025-03 fsync-order measurement, as a success-path
    test: the fsync calls are recorded through the real os.fsync
    and the created directories' parents must appear."""

    def test_backup_root_creation_fsyncs_parent_chain(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            registry = ULIDRegistry(tmp / "live")
            MonotonicULIDIssuer(registry).issue()
            root = tmp / "deep" / "deeper" / "backup"
            calls, patcher = _record_fsyncs()
            with patcher:
                registry.create_backup(root)
            fsynced = [c for c in calls if c]
            # Every newly created level's parent was fsynced:
            # tmp (for deep), deep (for deeper), deeper (for the
            # root itself) and the root (for its contents).
            for expected in (tmp, tmp / "deep", root.parent, root):
                self.assertIn(_real(expected), fsynced)
            # The root's parent was fsynced BEFORE the CURRENT
            # pointer write completed (the tmp-file fsync of the
            # atomic CURRENT update is the ordering witness).
            current_writes = [
                i for i, c in enumerate(fsynced)
                if c.startswith(_real(root) + "/CURRENT.tmp")]
            self.assertTrue(current_writes)
            self.assertLess(
                fsynced.index(_real(root.parent)),
                current_writes[0])

    def test_backup_root_creation_fsyncs_parent_chain_revision(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            issuer = StoredRevisionIssuer(tmp / "live")
            self.assertEqual(issuer.issue("rec"), 1)
            root = tmp / "deep" / "deeper" / "backup"
            calls, patcher = _record_fsyncs()
            with patcher:
                issuer.create_backup(root)
            fsynced = [c for c in calls if c]
            for expected in (tmp, tmp / "deep", root.parent, root):
                self.assertIn(_real(expected), fsynced)
            current_writes = [
                i for i, c in enumerate(fsynced)
                if c.startswith(_real(root) + "/CURRENT.tmp")]
            self.assertTrue(current_writes)
            self.assertLess(
                fsynced.index(_real(root.parent)),
                current_writes[0])

    def test_restore_destination_creation_fsyncs_parent(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            registry = ULIDRegistry(tmp / "live")
            kept = MonotonicULIDIssuer(registry).issue()
            root = tmp / "backup"
            registry.create_backup(root)
            target = tmp / "newparent" / "tgt"
            calls, patcher = _record_fsyncs()
            with patcher:
                restored = ULIDRegistry.restore(target, root)
            self.assertTrue(restored.contains(kept))
            fsynced = [c for c in calls if c]
            # The restore target's parent chain was created with
            # persisted entries: tmp (for newparent) and
            # newparent (for tgt).
            self.assertIn(_real(tmp), fsynced)
            self.assertIn(_real(tmp / "newparent"), fsynced)

    def test_state_directory_creation_fsyncs_parent(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            calls, patcher = _record_fsyncs()
            with patcher:
                ULIDRegistry(tmp / "p" / "live")
            fsynced = [c for c in calls if c]
            self.assertIn(_real(tmp), fsynced)
            self.assertIn(_real(tmp / "p"), fsynced)


if __name__ == "__main__":
    unittest.main()
