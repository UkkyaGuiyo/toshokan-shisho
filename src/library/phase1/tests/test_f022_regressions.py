"""F022 regression tests for the design-review audit.

Her three reproduced defects, encoded as adversarial tests:

  * F022-01: the anchor's registry_id was NOT part of the
    verified-state cache key, so changing ONLY registry_id in the
    anchor let a live instance keep issuing, after which the
    anchor was silently overwritten with the live values
    (auto-repair of a broken witness). Tests tamper each anchor
    identity field (registry_id, seq, tip) individually, on a live
    instance and across restart: issuance must refuse with the
    established state errors and the anchor file must remain
    byte-identical (never repaired, never advanced).
  * F022-02: the read APIs served the snapshot directly. Her
    forgeries -- a never-issued ULID added to the snapshot's
    issued set, and a snapshot last_issued of 42 against a journal
    proving 1 -- were returned as true values. Now contains(),
    last_issued(), is_deleted() and history() serve only
    journal-verified state loaded under the lock, and the forged
    states raise StateCorruptedError instead of returning values.
    A concurrent read-during-write sanity test is included.
  * F022-03: restore() validated the backup, then RE-READ the
    backup journal for the actual write, so a post-validation
    swap changed what got restored; and a restore that failed
    midway left a half-written state set in the destination. Now
    each backup component is read once, validated as bytes, and
    restored from those same bytes, and the commit is staged with
    rollback to the exact pre-restore bytes on failure.
"""
import json
import threading
import unittest
from pathlib import Path
from unittest import mock

from revision_issuance import (StateCorruptedError as RevCorrupted,
                               StateLostError as RevLost,
                               StateRestoreError as RevRestore,
                               StoredRevisionIssuer)
from ulid_issuance import (MonotonicULIDIssuer, StateCorruptedError,
                           StateLostError, StateRestoreError,
                           ULIDRegistry, encode_ulid)

import tempfile


def _anchor_of(directory, suffix):
    directory = Path(directory)
    return directory.parent / (directory.name + suffix)


def _read_json(path):
    with Path(path).open(encoding="utf-8") as f:
        return json.load(f)


def _published_set(backup_root):
    """The generation directory the backup root's CURRENT
    pointer names (F024-02 layout)."""
    return backup_root / (backup_root / "CURRENT") \
        .read_text(encoding="utf-8").strip()


def _tamper_anchor(directory, suffix, field, value):
    anchor_path = _anchor_of(directory, suffix)
    anchor = _read_json(anchor_path)
    anchor[field] = value
    anchor_path.write_text(json.dumps(anchor), encoding="utf-8")
    return anchor_path, anchor_path.read_bytes()


# ------------------------------------------------------------- F022-01 --

class AnchorIdentityCacheKeyULIDTest(unittest.TestCase):
    """Her F022-01 repro, field by field, for the ULID registry."""

    def _live_registry(self, tmp):
        d = Path(tmp) / "live"
        registry = ULIDRegistry(d)
        issuer = MonotonicULIDIssuer(registry)
        kept = issuer.issue()
        return d, registry, issuer, kept

    def test_registry_id_tamper_on_live_instance_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            d, registry, issuer, kept = self._live_registry(tmp)
            anchor = _read_json(_anchor_of(d, ".ulid-anchor.json"))
            other = "0" * 32 if anchor["registry_id"] != "0" * 32 \
                else "1" * 32
            self.assertEqual(len(other), len(anchor["registry_id"]))
            anchor_path, tampered_bytes = _tamper_anchor(
                d, ".ulid-anchor.json", "registry_id", other)
            with self.assertRaises(StateCorruptedError):
                issuer.issue()
            # The broken witness is NOT repaired or overwritten.
            self.assertEqual(anchor_path.read_bytes(),
                             tampered_bytes)
            # And the refusal is stable: no silent heal on retry.
            with self.assertRaises(StateCorruptedError):
                registry.contains(kept)
            self.assertEqual(anchor_path.read_bytes(),
                             tampered_bytes)

    def test_registry_id_tamper_across_restart_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            d, registry, issuer, kept = self._live_registry(tmp)
            anchor = _read_json(_anchor_of(d, ".ulid-anchor.json"))
            other = "f" * 32 if anchor["registry_id"] != "f" * 32 \
                else "e" * 32
            anchor_path, tampered_bytes = _tamper_anchor(
                d, ".ulid-anchor.json", "registry_id", other)
            with self.assertRaises(StateCorruptedError):
                ULIDRegistry(d)
            self.assertEqual(anchor_path.read_bytes(),
                             tampered_bytes)

    def test_seq_tamper_on_live_instance_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            d, registry, issuer, kept = self._live_registry(tmp)
            anchor_path, tampered_bytes = _tamper_anchor(
                d, ".ulid-anchor.json", "seq", 99)
            with self.assertRaises(StateLostError):
                issuer.issue()
            self.assertEqual(anchor_path.read_bytes(),
                             tampered_bytes)

    def test_tip_tamper_on_live_instance_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            d, registry, issuer, kept = self._live_registry(tmp)
            anchor_path, tampered_bytes = _tamper_anchor(
                d, ".ulid-anchor.json", "tip", "0" * 64)
            with self.assertRaises(StateCorruptedError):
                issuer.issue()
            self.assertEqual(anchor_path.read_bytes(),
                             tampered_bytes)


class AnchorIdentityCacheKeyRevisionTest(unittest.TestCase):
    """Her F022-01 repro, field by field, for the revision issuer."""

    def _live_issuer(self, tmp):
        d = Path(tmp) / "live"
        issuer = StoredRevisionIssuer(d)
        self.assertEqual(issuer.issue("record-A"), 1)
        return d, issuer

    def test_registry_id_tamper_on_live_instance_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            d, issuer = self._live_issuer(tmp)
            anchor = _read_json(
                _anchor_of(d, ".revision-anchor.json"))
            other = "0" * 32 if anchor["registry_id"] != "0" * 32 \
                else "1" * 32
            anchor_path, tampered_bytes = _tamper_anchor(
                d, ".revision-anchor.json", "registry_id", other)
            with self.assertRaises(RevCorrupted):
                issuer.issue("record-A")
            self.assertEqual(anchor_path.read_bytes(),
                             tampered_bytes)
            with self.assertRaises(RevCorrupted):
                StoredRevisionIssuer(d)
            self.assertEqual(anchor_path.read_bytes(),
                             tampered_bytes)

    def test_seq_tamper_on_live_instance_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            d, issuer = self._live_issuer(tmp)
            anchor_path, tampered_bytes = _tamper_anchor(
                d, ".revision-anchor.json", "seq", 99)
            with self.assertRaises(RevLost):
                issuer.issue("record-A")
            self.assertEqual(anchor_path.read_bytes(),
                             tampered_bytes)

    def test_tip_tamper_on_live_instance_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            d, issuer = self._live_issuer(tmp)
            anchor_path, tampered_bytes = _tamper_anchor(
                d, ".revision-anchor.json", "tip", "0" * 64)
            with self.assertRaises(RevCorrupted):
                issuer.issue("record-A")
            self.assertEqual(anchor_path.read_bytes(),
                             tampered_bytes)


# ------------------------------------------------------------- F022-02 --

class VerifiedReadApisULIDTest(unittest.TestCase):
    """Her F022-02 forgery: an unissued ULID in the snapshot."""

    def test_forged_snapshot_entry_is_not_served(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "live"
            registry = ULIDRegistry(d)
            kept = MonotonicULIDIssuer(registry).issue()
            forged = encode_ulid(1_700_000_000_000, 424242)
            self.assertNotEqual(forged, kept)
            self.assertFalse(registry.contains(forged))
            # Her exact move: add the never-issued ULID to the
            # snapshot's issued set; journal seq/tip untouched.
            snap_path = d / "ulid_registry.json"
            snap = _read_json(snap_path)
            snap["issued"] = sorted(snap["issued"] + [forged])
            snap_path.write_text(
                json.dumps(snap, ensure_ascii=False, indent=1),
                encoding="utf-8")
            # The read must Fail Closed, never return True.
            with self.assertRaises(StateCorruptedError):
                registry.contains(forged)
            with self.assertRaises(StateCorruptedError):
                registry.contains(kept)
            # A fresh instance refuses at construction, too.
            with self.assertRaises(StateCorruptedError):
                ULIDRegistry(d)

    def test_verified_reads_serve_journal_truth(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "live"
            registry = ULIDRegistry(d)
            issuer = MonotonicULIDIssuer(registry)
            a = issuer.issue()
            b = issuer.issue()
            registry.mark_deleted(b)
            self.assertTrue(registry.contains(a))
            # Tombstoned IDs are known to the registry (never
            # reusable), so contains() reports them.
            self.assertTrue(registry.contains(b))
            self.assertFalse(registry.contains(
                encode_ulid(1_700_000_000_000, 777)))
            events = registry.history()
            self.assertEqual([e[1] for e in events],
                             ["init", "issue", "issue", "delete"])


class VerifiedReadApisRevisionTest(unittest.TestCase):
    """Her F022-02 forgery: snapshot last_issued 42, journal 1."""

    def test_forged_last_issued_is_not_served(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "live"
            issuer = StoredRevisionIssuer(d)
            self.assertEqual(issuer.issue("record-A"), 1)
            snap_path = d / "revision_state.json"
            snap = _read_json(snap_path)
            snap["records"]["record-A"]["last_issued"] = 42
            snap_path.write_text(
                json.dumps(snap, ensure_ascii=False, indent=1),
                encoding="utf-8")
            # The read must Fail Closed, never return 42.
            with self.assertRaises(RevCorrupted):
                issuer.last_issued("record-A")
            with self.assertRaises(RevCorrupted):
                issuer.is_deleted("record-A")
            with self.assertRaises(RevCorrupted):
                StoredRevisionIssuer(d)

    def test_verified_reads_serve_journal_truth(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "live"
            issuer = StoredRevisionIssuer(d)
            self.assertEqual(issuer.issue("record-A"), 1)
            self.assertEqual(issuer.issue("record-A"), 2)
            issuer.mark_deleted("record-B")
            self.assertEqual(issuer.last_issued("record-A"), 2)
            self.assertEqual(issuer.last_issued("record-B"), 0)
            self.assertFalse(issuer.is_deleted("record-A"))
            self.assertTrue(issuer.is_deleted("record-B"))
            events = issuer.history()
            self.assertEqual([e[1] for e in events],
                             ["init", "issue", "issue", "delete"])


class ConcurrentReadDuringWriteTest(unittest.TestCase):
    """Reads under the lock stay consistent while writes proceed."""

    def test_ulid_contains_during_issuance(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "live"
            registry = ULIDRegistry(d)
            issuer = MonotonicULIDIssuer(registry)
            known = issuer.issue()
            never = encode_ulid(1_700_000_000_000, 31337)
            errors = []

            def writer():
                try:
                    for _ in range(30):
                        issuer.issue()
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)

            def reader():
                try:
                    for _ in range(60):
                        if not registry.contains(known):
                            errors.append(
                                AssertionError("known ULID lost"))
                        if registry.contains(never):
                            errors.append(
                                AssertionError("phantom ULID"))
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)

            threads = [threading.Thread(target=writer)] + \
                [threading.Thread(target=reader) for _ in range(3)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(errors, [])

    def test_revision_last_issued_during_issuance(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "live"
            issuer = StoredRevisionIssuer(d)
            self.assertEqual(issuer.issue("rec"), 1)
            errors = []

            def writer():
                try:
                    for _ in range(30):
                        issuer.issue("rec")
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)

            def reader():
                try:
                    for _ in range(60):
                        value = issuer.last_issued("rec")
                        if not 1 <= value <= 31:
                            errors.append(AssertionError(
                                "counter out of range: %r" % value))
                        if issuer.is_deleted("rec"):
                            errors.append(AssertionError(
                                "live record reported deleted"))
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)

            threads = [threading.Thread(target=writer)] + \
                [threading.Thread(target=reader) for _ in range(3)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(errors, [])
            self.assertEqual(issuer.last_issued("rec"), 31)


# ------------------------------------------------------------- F022-03 --

class RestoreVerifiedBytesULIDTest(unittest.TestCase):
    """Backup swapped after validation: restore uses the bytes it
    verified, not whatever the backup holds later."""

    def test_post_validation_swap_does_not_change_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            src = tmp / "src"
            backup = tmp / "backup"
            registry = ULIDRegistry(src)
            kept = MonotonicULIDIssuer(registry).issue()
            registry.create_backup(backup)
            # F024-02 contract change (layout only): components
            # live in the CURRENT generation directory.
            gen = _published_set(backup)
            verified_journal = (gen / "ulid_registry.journal.jsonl") \
                .read_bytes()
            tgt = tmp / "tgt"

            def swap_backup():
                # Her injection: an invalid line appended to the
                # backup journal AFTER validation, BEFORE the
                # restore writes anything.
                with (gen / "ulid_registry.journal.jsonl") \
                        .open("a", encoding="utf-8") as f:
                    f.write('{"seq": 99, "type": "issue", '
                            '"ulid": "01ARZ3NDEKTSV4RRFFQ69G5FAV", '
                            '"prev": "x", "hash": "y"}\n')

            restored = ULIDRegistry.restore(
                tgt, backup, _pre_lock_hook=swap_backup)
            # The restore completed from the VERIFIED bytes: the
            # injected line is not in the restored journal, and
            # the restored registry serves the original value.
            self.assertEqual(
                (tgt / "ulid_registry.journal.jsonl").read_bytes(),
                verified_journal)
            self.assertTrue(restored.contains(kept))

    def test_corrupt_backup_fails_and_target_stays_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            src = tmp / "src"
            backup = tmp / "backup"
            registry = ULIDRegistry(src)
            MonotonicULIDIssuer(registry).issue()
            registry.create_backup(backup)
            # F024-02 contract change (layout only), as above.
            with (_published_set(backup)
                  / "ulid_registry.journal.jsonl") \
                    .open("a", encoding="utf-8") as f:
                f.write("not json at all\n")
            tgt = tmp / "tgt"
            with self.assertRaises(StateCorruptedError):
                ULIDRegistry.restore(tgt, backup)
            self.assertFalse((tgt / "ulid_registry.json").exists())
            self.assertFalse(
                (tgt / "ulid_registry.journal.jsonl").exists())
            self.assertFalse(
                (tgt / "ulid_registry.initialized").exists())


class RestoreAtomicityULIDTest(unittest.TestCase):
    """A restore that fails mid-commit leaves the destination at
    its exact pre-restore state."""

    def test_failure_after_files_placed_rolls_back_to_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            backup = tmp / "backup"
            registry = ULIDRegistry(d)
            kept = MonotonicULIDIssuer(registry).issue()
            registry.create_backup(backup)
            anchor_path = _anchor_of(d, ".ulid-anchor.json")
            anchor_before = anchor_path.read_bytes()
            # Standard recovery situation: the whole state set is
            # gone, the anchor survives.
            for name in ("ulid_registry.json",
                         "ulid_registry.journal.jsonl",
                         "ulid_registry.initialized"):
                (d / name).unlink()
            with mock.patch.object(
                    ULIDRegistry, "_write_anchor",
                    side_effect=RuntimeError("injected failure")):
                with self.assertRaises(RuntimeError):
                    ULIDRegistry.restore(d, backup)
            # Nothing half-written remains; the anchor is intact.
            self.assertFalse((d / "ulid_registry.json").exists())
            self.assertFalse(
                (d / "ulid_registry.journal.jsonl").exists())
            self.assertFalse(
                (d / "ulid_registry.initialized").exists())
            self.assertEqual(anchor_path.read_bytes(),
                             anchor_before)
            # And the unpatched restore now succeeds cleanly.
            restored = ULIDRegistry.restore(d, backup)
            self.assertTrue(restored.contains(kept))

    def test_failure_with_live_journal_rolls_back_exact_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            backup = tmp / "backup"
            registry = ULIDRegistry(d)
            issuer = MonotonicULIDIssuer(registry)
            issuer.issue()
            kept = issuer.issue()
            registry.create_backup(backup)
            journal_before = (d / "ulid_registry.journal.jsonl") \
                .read_bytes()
            marker_before = (d / "ulid_registry.initialized") \
                .read_bytes()
            anchor_path = _anchor_of(d, ".ulid-anchor.json")
            anchor_before = anchor_path.read_bytes()
            # Only the snapshot is lost; journal/marker/anchor live.
            (d / "ulid_registry.json").unlink()
            with mock.patch.object(
                    ULIDRegistry, "_write_anchor",
                    side_effect=RuntimeError("injected failure")):
                with self.assertRaises(RuntimeError):
                    ULIDRegistry.restore(d, backup)
            self.assertFalse((d / "ulid_registry.json").exists())
            self.assertEqual(
                (d / "ulid_registry.journal.jsonl").read_bytes(),
                journal_before)
            self.assertEqual(
                (d / "ulid_registry.initialized").read_bytes(),
                marker_before)
            self.assertEqual(anchor_path.read_bytes(),
                             anchor_before)
            restored = ULIDRegistry.restore(d, backup)
            self.assertTrue(restored.contains(kept))


class RestoreVerifiedBytesRevisionTest(unittest.TestCase):
    def test_post_validation_swap_does_not_change_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            src = tmp / "src"
            backup = tmp / "backup"
            issuer = StoredRevisionIssuer(src)
            self.assertEqual(issuer.issue("rec"), 1)
            issuer.create_backup(backup)
            # F024-02 contract change (layout only), as above.
            gen = _published_set(backup)
            verified_journal = \
                (gen / "revision_state.journal.jsonl").read_bytes()
            tgt = tmp / "tgt"

            def swap_backup():
                with (gen / "revision_state.journal.jsonl") \
                        .open("a", encoding="utf-8") as f:
                    f.write('{"seq": 99, "type": "issue", '
                            '"record_id": "evil", "value": 99, '
                            '"prev": "x", "hash": "y"}\n')

            restored = StoredRevisionIssuer.restore(
                tgt, backup, _pre_lock_hook=swap_backup)
            self.assertEqual(
                (tgt / "revision_state.journal.jsonl").read_bytes(),
                verified_journal)
            self.assertEqual(restored.last_issued("rec"), 1)
            self.assertEqual(restored.last_issued("evil"), 0)

    def test_corrupt_backup_fails_and_target_stays_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            src = tmp / "src"
            backup = tmp / "backup"
            issuer = StoredRevisionIssuer(src)
            issuer.issue("rec")
            issuer.create_backup(backup)
            # F024-02 contract change (layout only), as above.
            with (_published_set(backup)
                  / "revision_state.journal.jsonl") \
                    .open("a", encoding="utf-8") as f:
                f.write("not json at all\n")
            tgt = tmp / "tgt"
            with self.assertRaises(RevCorrupted):
                StoredRevisionIssuer.restore(tgt, backup)
            self.assertFalse((tgt / "revision_state.json").exists())
            self.assertFalse(
                (tgt / "revision_state.journal.jsonl").exists())
            self.assertFalse(
                (tgt / "revision_state.initialized").exists())


class RestoreAtomicityRevisionTest(unittest.TestCase):
    def test_failure_after_files_placed_rolls_back_to_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            backup = tmp / "backup"
            issuer = StoredRevisionIssuer(d)
            self.assertEqual(issuer.issue("rec"), 1)
            issuer.create_backup(backup)
            anchor_path = _anchor_of(d, ".revision-anchor.json")
            anchor_before = anchor_path.read_bytes()
            for name in ("revision_state.json",
                         "revision_state.journal.jsonl",
                         "revision_state.initialized"):
                (d / name).unlink()
            with mock.patch.object(
                    StoredRevisionIssuer, "_write_anchor",
                    side_effect=RuntimeError("injected failure")):
                with self.assertRaises(RuntimeError):
                    StoredRevisionIssuer.restore(d, backup)
            self.assertFalse((d / "revision_state.json").exists())
            self.assertFalse(
                (d / "revision_state.journal.jsonl").exists())
            self.assertFalse(
                (d / "revision_state.initialized").exists())
            self.assertEqual(anchor_path.read_bytes(),
                             anchor_before)
            restored = StoredRevisionIssuer.restore(d, backup)
            self.assertEqual(restored.last_issued("rec"), 1)
            self.assertEqual(restored.issue("rec"), 2)


if __name__ == "__main__":
    unittest.main()
