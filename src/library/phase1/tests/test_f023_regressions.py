"""F023 regression tests for the design-review audit.

Her three new reproduced defects, encoded as adversarial tests:

  * F023-01: the initialized marker was not validated on the
    normal load path -- changing the marker's registry_id was
    detected by NEITHER a live instance NOR a fresh one, and new
    initialization accepted the tampered marker. Now an existing
    marker is strictly validated and cross-checked against the
    journal on every full load; foreign or malformed content is
    StateCorruptedError and is never repaired. Absence next to a
    live state set is the one specified repairable case (the
    journal is the primary witness; a crash during first init
    writes journal and snapshot before the marker), and the
    marker is recreated ONLY after the full verification --
    including the anchor's (seq, tip) point check -- has passed,
    so a rollback paired with marker deletion is still refused
    and recreates nothing.
  * F023-02: the verified-state cache key identified the journal
    and snapshot only by (size, mtime_ns). Her repro: change one
    hash character in the journal, keep the size, restore
    mtime_ns -- a live instance served the cached state and
    detected nothing (a fresh instance caught it). The key now
    carries (st_dev, st_ino, st_size, st_mtime_ns, st_ctime_ns,
    SHA-256 of the bytes) for journal, snapshot AND marker, so
    the live instance detects the edit too.
  * F023-03: create_backup() took its snapshot under the
    registry lock but wrote the component files into the
    destination AFTER releasing it, with no destination
    exclusion: two concurrent backups interleaved and BOTH
    reported success over a mixed, unrestorable set. Creation is
    now staged (dedicated staging directory, fsync, full
    validation of the staged bytes) and published under a
    per-destination lock by directory rename; an older staged
    generation never rolls a verified newer published set back,
    and restore() reads the published set under the same lock.
"""
import json
import os
import threading
import unittest
from pathlib import Path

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


def _tamper_marker(marker_path, registry_id):
    marker = _read_json(marker_path)
    marker["registry_id"] = registry_id
    marker_path.write_text(json.dumps(marker), encoding="utf-8")
    return marker_path.read_bytes()


def _published_set(backup_root):
    """The generation directory the backup root's CURRENT
    pointer names (F024-02 layout: published sets live in
    immutable generation directories under the root)."""
    return backup_root / (backup_root / "CURRENT") \
        .read_text(encoding="utf-8").strip()


def _other_id(registry_id):
    return "0" * len(registry_id) \
        if registry_id != "0" * len(registry_id) \
        else "1" * len(registry_id)


def _rewrite_same_size(path, transform):
    """Apply a text transform that must preserve the byte length,
    then restore the original mtime_ns (her F023-02 repro)."""
    st = os.stat(path)
    text = path.read_text(encoding="utf-8")
    new = transform(text)
    assert len(new.encode("utf-8")) == len(text.encode("utf-8"))
    path.write_text(new, encoding="utf-8")
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))


# ------------------------------------------------------------- F023-01 --

class MarkerValidationULIDTest(unittest.TestCase):
    """Her F023-01 repro for the ULID registry, plus the
    specified absence handling."""

    def _live(self, tmp):
        d = Path(tmp) / "live"
        registry = ULIDRegistry(d)
        kept = MonotonicULIDIssuer(registry).issue()
        return d, registry, kept

    def test_marker_registry_id_tamper_detected_live(self):
        with tempfile.TemporaryDirectory() as tmp:
            d, registry, kept = self._live(tmp)
            marker_path = d / "ulid_registry.initialized"
            registry_id = _read_json(marker_path)["registry_id"]
            tampered = _tamper_marker(marker_path,
                                      _other_id(registry_id))
            with self.assertRaises(StateCorruptedError):
                registry.contains(kept)
            # The foreign marker is NOT repaired or overwritten.
            self.assertEqual(marker_path.read_bytes(), tampered)

    def test_marker_registry_id_tamper_detected_on_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            d, registry, kept = self._live(tmp)
            marker_path = d / "ulid_registry.initialized"
            registry_id = _read_json(marker_path)["registry_id"]
            tampered = _tamper_marker(marker_path,
                                      _other_id(registry_id))
            with self.assertRaises(StateCorruptedError):
                ULIDRegistry(d)
            self.assertEqual(marker_path.read_bytes(), tampered)

    def test_marker_corrupt_json_detected_live_and_on_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            d, registry, kept = self._live(tmp)
            marker_path = d / "ulid_registry.initialized"
            marker_path.write_text("{ this is not json",
                                   encoding="utf-8")
            with self.assertRaises(StateCorruptedError):
                registry.contains(kept)
            with self.assertRaises(StateCorruptedError):
                ULIDRegistry(d)

    def test_marker_deletion_repaired_after_full_verification(self):
        with tempfile.TemporaryDirectory() as tmp:
            d, registry, kept = self._live(tmp)
            marker_path = d / "ulid_registry.initialized"
            original = marker_path.read_bytes()
            marker_path.unlink()
            # Live instance: the deletion breaks the cache key,
            # full verification passes (journal + snapshot +
            # anchor all agree), and the marker is recreated
            # naming the journal-proven registry_id.
            self.assertTrue(registry.contains(kept))
            self.assertEqual(marker_path.read_bytes(), original)
            # Restart sees the same, now-complete set.
            self.assertTrue(ULIDRegistry(d).contains(kept))

    def test_marker_deletion_cannot_launder_a_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            registry = ULIDRegistry(d)
            genesis_journal = (d / "ulid_registry.journal.jsonl") \
                .read_bytes()
            genesis_state = (d / "ulid_registry.json").read_bytes()
            MonotonicULIDIssuer(registry).issue()  # anchor seq -> 1
            # Roll the state back to genesis AND delete the
            # marker: the anchor check must refuse BEFORE any
            # marker recreation.
            (d / "ulid_registry.journal.jsonl").write_bytes(
                genesis_journal)
            (d / "ulid_registry.json").write_bytes(genesis_state)
            (d / "ulid_registry.initialized").unlink()
            with self.assertRaises(StateLostError):
                ULIDRegistry(d)
            self.assertFalse(
                (d / "ulid_registry.initialized").exists())


class MarkerValidationRevisionTest(unittest.TestCase):
    """Her F023-01 repro for the revision issuer, mirrored."""

    def _live(self, tmp):
        d = Path(tmp) / "live"
        issuer = StoredRevisionIssuer(d)
        self.assertEqual(issuer.issue("rec"), 1)
        return d, issuer

    def test_marker_registry_id_tamper_detected_live(self):
        with tempfile.TemporaryDirectory() as tmp:
            d, issuer = self._live(tmp)
            marker_path = d / "revision_state.initialized"
            registry_id = _read_json(marker_path)["registry_id"]
            tampered = _tamper_marker(marker_path,
                                      _other_id(registry_id))
            with self.assertRaises(RevCorrupted):
                issuer.last_issued("rec")
            self.assertEqual(marker_path.read_bytes(), tampered)

    def test_marker_registry_id_tamper_detected_on_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            d, issuer = self._live(tmp)
            marker_path = d / "revision_state.initialized"
            registry_id = _read_json(marker_path)["registry_id"]
            tampered = _tamper_marker(marker_path,
                                      _other_id(registry_id))
            with self.assertRaises(RevCorrupted):
                StoredRevisionIssuer(d)
            self.assertEqual(marker_path.read_bytes(), tampered)

    def test_marker_corrupt_json_detected_live_and_on_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            d, issuer = self._live(tmp)
            marker_path = d / "revision_state.initialized"
            marker_path.write_text("{ this is not json",
                                   encoding="utf-8")
            with self.assertRaises(RevCorrupted):
                issuer.last_issued("rec")
            with self.assertRaises(RevCorrupted):
                StoredRevisionIssuer(d)

    def test_marker_deletion_repaired_after_full_verification(self):
        with tempfile.TemporaryDirectory() as tmp:
            d, issuer = self._live(tmp)
            marker_path = d / "revision_state.initialized"
            original = marker_path.read_bytes()
            marker_path.unlink()
            self.assertEqual(issuer.last_issued("rec"), 1)
            self.assertEqual(marker_path.read_bytes(), original)
            self.assertEqual(
                StoredRevisionIssuer(d).last_issued("rec"), 1)

    def test_marker_deletion_cannot_launder_a_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            issuer = StoredRevisionIssuer(d)
            genesis_journal = (d / "revision_state.journal.jsonl") \
                .read_bytes()
            genesis_state = (d / "revision_state.json").read_bytes()
            issuer.issue("rec")  # anchor seq -> 1
            (d / "revision_state.journal.jsonl").write_bytes(
                genesis_journal)
            (d / "revision_state.json").write_bytes(genesis_state)
            (d / "revision_state.initialized").unlink()
            with self.assertRaises(RevLost):
                StoredRevisionIssuer(d)
            self.assertFalse(
                (d / "revision_state.initialized").exists())


# ------------------------------------------------------------- F023-02 --

class CacheIdentityULIDTest(unittest.TestCase):
    """Her F023-02 repro, step for step, for the ULID registry."""

    def test_journal_hash_char_edit_detected_by_live_instance(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "live"
            registry = ULIDRegistry(d)
            kept = MonotonicULIDIssuer(registry).issue()
            # Step 1: warm the verified-state cache.
            self.assertTrue(registry.contains(kept))
            tip = _read_json(
                _anchor_of(d, ".ulid-anchor.json"))["tip"]
            journal = d / "ulid_registry.journal.jsonl"
            self.assertEqual(
                journal.read_text(encoding="utf-8").count(tip), 1)
            flipped = ("0" if tip[0] != "0" else "1") + tip[1:]
            # Steps 2-4: one hash character changed, size kept,
            # mtime_ns restored. (ctime_ns cannot be restored --
            # and the content hash in the key differs regardless.)
            _rewrite_same_size(
                journal, lambda text: text.replace(tip, flipped))
            # Step 5: the LIVE instance must now detect it (the
            # pre-F023 key matched and served the cached state).
            with self.assertRaises(StateCorruptedError):
                registry.contains(kept)
            # Step 6: a fresh instance detects it too (control --
            # this already held before the fix).
            with self.assertRaises(StateCorruptedError):
                ULIDRegistry(d)

    def test_snapshot_edit_detected_by_live_instance(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "live"
            registry = ULIDRegistry(d)
            kept = MonotonicULIDIssuer(registry).issue()
            self.assertTrue(registry.contains(kept))  # warm cache
            forged = encode_ulid(1_700_000_000_000, 123456789)
            self.assertNotEqual(forged, kept)
            snapshot = d / "ulid_registry.json"
            _rewrite_same_size(
                snapshot, lambda text: text.replace(kept, forged))
            with self.assertRaises(StateCorruptedError):
                registry.contains(kept)


class CacheIdentityRevisionTest(unittest.TestCase):
    """Her F023-02 repro for the revision issuer, mirrored."""

    def test_journal_hash_char_edit_detected_by_live_instance(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "live"
            issuer = StoredRevisionIssuer(d)
            self.assertEqual(issuer.issue("rec"), 1)
            self.assertEqual(issuer.last_issued("rec"), 1)  # warm
            tip = _read_json(
                _anchor_of(d, ".revision-anchor.json"))["tip"]
            journal = d / "revision_state.journal.jsonl"
            self.assertEqual(
                journal.read_text(encoding="utf-8").count(tip), 1)
            flipped = ("0" if tip[0] != "0" else "1") + tip[1:]
            _rewrite_same_size(
                journal, lambda text: text.replace(tip, flipped))
            with self.assertRaises(RevCorrupted):
                issuer.last_issued("rec")
            with self.assertRaises(RevCorrupted):
                StoredRevisionIssuer(d)

    def test_snapshot_edit_detected_by_live_instance(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "live"
            issuer = StoredRevisionIssuer(d)
            self.assertEqual(issuer.issue("rec"), 1)
            self.assertEqual(issuer.last_issued("rec"), 1)  # warm
            snapshot = d / "revision_state.json"
            _rewrite_same_size(
                snapshot,
                lambda text: text.replace('"last_issued": 1',
                                          '"last_issued": 2'))
            with self.assertRaises(RevCorrupted):
                issuer.last_issued("rec")


# ------------------------------------------------------------- F023-03 --

class ConcurrentBackupULIDTest(unittest.TestCase):
    """Her F023-03 race, reproduced through the _snapshot_hook
    seam at the exact window where it lived."""

    def test_interleaved_race_keeps_newest_verified_set(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            dest = tmp / "backup"
            registry = ULIDRegistry(d)
            issuer = MonotonicULIDIssuer(registry)
            first = issuer.issue()              # generation 1
            a_staged = threading.Event()
            b_done = threading.Event()
            a_errors = []

            def stall():
                a_staged.set()
                b_done.wait(30)

            def run_a():
                try:
                    registry.create_backup(
                        dest, _snapshot_hook=stall)
                except BaseException as exc:
                    a_errors.append(exc)

            thread_a = threading.Thread(target=run_a)
            thread_a.start()
            self.assertTrue(a_staged.wait(30))
            # Process B: the state advances and its backup of the
            # NEWER generation publishes completely.
            second = issuer.issue()             # generation 2
            ULIDRegistry(d).create_backup(dest)
            b_done.set()
            thread_a.join(30)
            self.assertFalse(thread_a.is_alive())
            # A is refused: publishing its older generation over
            # the verified newer set would roll the backup back.
            # (Pre-F023, both reported success over a mixed set.)
            self.assertEqual(len(a_errors), 1)
            self.assertIsInstance(a_errors[0], StateRestoreError)
            # The destination holds ONE complete verified set --
            # the newest generation -- and it restores cleanly.
            # F024-02 contract change (layout only): the
            # published set's meta lives in the generation
            # directory CURRENT names.
            self.assertEqual(
                _read_json(_published_set(dest)
                           / "backup_meta.json")["generation"],
                2)
            restored = ULIDRegistry.restore(tmp / "tgt", dest)
            self.assertTrue(restored.contains(first))
            self.assertTrue(restored.contains(second))
            leftovers = [p.name for p in tmp.iterdir()
                         if "backup-stage" in p.name
                         or "backup-old" in p.name]
            self.assertEqual(leftovers, [])

    def test_restore_during_stalled_publish_reads_complete_set(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            dest = tmp / "backup"
            registry = ULIDRegistry(d)
            issuer = MonotonicULIDIssuer(registry)
            first = issuer.issue()              # generation 1
            registry.create_backup(dest)        # gen 1 published
            second = issuer.issue()             # generation 2
            a_staged = threading.Event()
            release_a = threading.Event()
            a_errors = []

            def stall():
                a_staged.set()
                release_a.wait(30)

            def run_a():
                try:
                    registry.create_backup(
                        dest, _snapshot_hook=stall)
                except BaseException as exc:
                    a_errors.append(exc)

            thread_a = threading.Thread(target=run_a)
            thread_a.start()
            self.assertTrue(a_staged.wait(30))
            # Mid-publish, restore reads the complete PREVIOUS
            # published set -- never a half-published mixture.
            mid = ULIDRegistry.restore(tmp / "mid", dest)
            self.assertTrue(mid.contains(first))
            self.assertFalse(mid.contains(second))
            release_a.set()
            thread_a.join(30)
            self.assertFalse(thread_a.is_alive())
            self.assertEqual(a_errors, [])
            after = ULIDRegistry.restore(tmp / "after", dest)
            self.assertTrue(after.contains(first))
            self.assertTrue(after.contains(second))

    def test_plain_concurrent_backups_both_succeed(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            dest = tmp / "backup"
            registry = ULIDRegistry(d)
            kept = MonotonicULIDIssuer(registry).issue()
            other = ULIDRegistry(d)
            barrier = threading.Barrier(2)
            errors = []

            def run(reg):
                try:
                    barrier.wait(30)
                    reg.create_backup(dest)
                except BaseException as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=run, args=(reg,))
                       for reg in (registry, other)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(30)
            self.assertEqual(errors, [])
            restored = ULIDRegistry.restore(tmp / "tgt", dest)
            self.assertTrue(restored.contains(kept))


class ConcurrentBackupRevisionTest(unittest.TestCase):
    """Her F023-03 race for the revision issuer, mirrored."""

    def test_interleaved_race_keeps_newest_verified_set(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            dest = tmp / "backup"
            issuer = StoredRevisionIssuer(d)
            self.assertEqual(issuer.issue("rec"), 1)   # gen 1
            a_staged = threading.Event()
            b_done = threading.Event()
            a_errors = []

            def stall():
                a_staged.set()
                b_done.wait(30)

            def run_a():
                try:
                    issuer.create_backup(dest,
                                         _snapshot_hook=stall)
                except BaseException as exc:
                    a_errors.append(exc)

            thread_a = threading.Thread(target=run_a)
            thread_a.start()
            self.assertTrue(a_staged.wait(30))
            self.assertEqual(issuer.issue("rec"), 2)   # gen 2
            StoredRevisionIssuer(d).create_backup(dest)
            b_done.set()
            thread_a.join(30)
            self.assertFalse(thread_a.is_alive())
            self.assertEqual(len(a_errors), 1)
            self.assertIsInstance(a_errors[0], RevRestore)
            # F024-02 contract change (layout only): the
            # published set's meta lives in the generation
            # directory CURRENT names.
            self.assertEqual(
                _read_json(_published_set(dest)
                           / "backup_meta.json")["generation"],
                2)
            restored = StoredRevisionIssuer.restore(
                tmp / "tgt", dest)
            self.assertEqual(restored.last_issued("rec"), 2)
            leftovers = [p.name for p in tmp.iterdir()
                         if "backup-stage" in p.name
                         or "backup-old" in p.name]
            self.assertEqual(leftovers, [])

    def test_restore_during_stalled_publish_reads_complete_set(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            dest = tmp / "backup"
            issuer = StoredRevisionIssuer(d)
            self.assertEqual(issuer.issue("rec"), 1)   # gen 1
            issuer.create_backup(dest)                 # published
            self.assertEqual(issuer.issue("rec"), 2)   # gen 2
            a_staged = threading.Event()
            release_a = threading.Event()
            a_errors = []

            def stall():
                a_staged.set()
                release_a.wait(30)

            def run_a():
                try:
                    issuer.create_backup(dest,
                                         _snapshot_hook=stall)
                except BaseException as exc:
                    a_errors.append(exc)

            thread_a = threading.Thread(target=run_a)
            thread_a.start()
            self.assertTrue(a_staged.wait(30))
            mid = StoredRevisionIssuer.restore(tmp / "mid", dest)
            self.assertEqual(mid.last_issued("rec"), 1)
            release_a.set()
            thread_a.join(30)
            self.assertFalse(thread_a.is_alive())
            self.assertEqual(a_errors, [])
            after = StoredRevisionIssuer.restore(
                tmp / "after", dest)
            self.assertEqual(after.last_issued("rec"), 2)

    def test_plain_concurrent_backups_both_succeed(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            dest = tmp / "backup"
            issuer = StoredRevisionIssuer(d)
            self.assertEqual(issuer.issue("rec"), 1)
            other = StoredRevisionIssuer(d)
            barrier = threading.Barrier(2)
            errors = []

            def run(iss):
                try:
                    barrier.wait(30)
                    iss.create_backup(dest)
                except BaseException as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=run, args=(iss,))
                       for iss in (issuer, other)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(30)
            self.assertEqual(errors, [])
            restored = StoredRevisionIssuer.restore(
                tmp / "tgt", dest)
            self.assertEqual(restored.last_issued("rec"), 1)


if __name__ == "__main__":
    unittest.main()
