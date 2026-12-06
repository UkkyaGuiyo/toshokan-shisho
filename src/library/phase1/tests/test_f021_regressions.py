"""F021 regression tests for the design-review audit.

Her exact reproduced sequences, added verbatim in structure:

  * F021-01 same-seq / different-tip alternate-history swap for
    BOTH issuers (her section 2 repro: register A, keep the anchor,
    build another valid hash chain under the same registry_id with
    B, swap state+journal, restart). The registry must STOP and
    the anchor must NOT be overwritten. A positive control proves
    the swapped chain is internally valid (it loads under its own
    matching anchor -- F024-01 contract change: the original
    no-anchor form relied on anchorless adoption, which her
    F024-01 ruling has since forbidden) and that an on-chain
    anchor one step behind still recovers (crash between journal
    append and anchor write).
  * F021-02 restore race injection: a competing initialization in
    the check-to-lock window (via the _pre_lock_hook test seam)
    must make restore refuse, leaving the competitor intact.
  * F021-03 corrupt backup marker JSON -> restore fails before
    writing anything; anchor_path inside the state directory is
    rejected for both issuers and for restore.
  * F021-04 register("not-a-ulid") and issue(42) are rejected
    BEFORE any journal append: the journal stays byte-identical
    and a restart is healthy.
  * F021-05 check_partial_applicability() with expected_identity:
    matching identity behaves as before; a mismatching identity
    yields STALE with no payload even when the hash would match.
"""
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path

from read_consistency import check_partial_applicability
from revision_issuance import (StateCorruptedError as RevCorrupted,
                               StateLostError as RevLost,
                               StateRestoreError as RevRestore,
                               StoredRevisionIssuer)
from revision_issuance import _event_hash as rev_event_hash
from ulid_issuance import (MonotonicULIDIssuer, StateCorruptedError,
                           StateLostError, StateRestoreError,
                           ULIDRegistry, encode_ulid)
from ulid_issuance import _event_hash as ulid_event_hash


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


# ------------------------------------------------------------- F021-01 --

class AlternateHistorySwapULIDTest(unittest.TestCase):
    """Her repro, step for step (audit section 2, F020-01)."""

    def test_same_seq_different_tip_swap_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            registry = ULIDRegistry(d)
            kept_a = MonotonicULIDIssuer(registry).issue()
            anchor_path = _anchor_of(d, ".ulid-anchor.json")
            anchor = _read_json(anchor_path)
            self.assertEqual(anchor["seq"], 1)
            anchor_bytes_before = anchor_path.read_bytes()
            registry_id = anchor["registry_id"]
            # Step 4 of her repro: build ANOTHER valid hash chain
            # under the SAME registry_id, registering ULID B.
            kept_b = encode_ulid(1_700_000_000_000, 987654321)
            self.assertNotEqual(kept_a, kept_b)
            init = {"seq": 0, "type": "init",
                    "registry_id": registry_id, "prev": None}
            init["hash"] = ulid_event_hash(init)
            issue = {"seq": 1, "type": "issue", "prev": init["hash"],
                     "ulid": kept_b}
            issue["hash"] = ulid_event_hash(issue)
            journal_alt = "".join(
                json.dumps(e, ensure_ascii=False, sort_keys=True)
                + "\n" for e in (init, issue))
            snapshot_alt = {
                "format": "ulid-registry/2",
                "registry_id": registry_id, "journal_seq": 1,
                "journal_tip": issue["hash"], "issued": [kept_b],
                "tombstones": []}
            # Sanity: the alternate chain is internally VALID.
            # F024-01 CONTRACT CHANGE (supersedes this control's
            # original form): the original control loaded the
            # chain with NO anchor at all, relying on the loader
            # adopting an anchorless state and rebuilding the
            # anchor from the journal. Her F024-01 ruling forbids
            # exactly that (anchor loss on an initialized state
            # is StateLostError; the anchor is never rebuilt from
            # the journal). The control therefore gives the chain
            # its own MATCHING anchor: with a witness that agrees
            # with it, the chain loads -- which is what proves
            # its internal validity.
            d2 = tmp / "witness-free"
            d2.mkdir()
            (d2 / "ulid_registry.journal.jsonl").write_text(
                journal_alt, encoding="utf-8")
            (d2 / "ulid_registry.json").write_text(
                json.dumps(snapshot_alt, ensure_ascii=False,
                           indent=1), encoding="utf-8")
            elsewhere = tmp / "elsewhere.ulid-anchor.json"
            elsewhere.write_text(json.dumps(
                {"format": "issuance-anchor/1",
                 "kind": "ulid-registry",
                 "registry_id": registry_id, "seq": 1,
                 "tip": issue["hash"]}), encoding="utf-8")
            free = ULIDRegistry(d2, anchor_path=elsewhere)
            self.assertTrue(free.contains(kept_b))
            # Step 5 of her repro: swap state + journal under the
            # kept anchor. Step 6: restart.
            (d / "ulid_registry.journal.jsonl").write_text(
                journal_alt, encoding="utf-8")
            (d / "ulid_registry.json").write_text(
                json.dumps(snapshot_alt, ensure_ascii=False,
                           indent=1), encoding="utf-8")
            with self.assertRaises(StateCorruptedError):
                ULIDRegistry(d)
            # The anchor must NOT have been overwritten with B, and
            # the refusal is stable across restarts (no auto-heal).
            self.assertEqual(anchor_path.read_bytes(),
                             anchor_bytes_before)
            with self.assertRaises(StateCorruptedError):
                ULIDRegistry(d)

    def test_on_chain_anchor_one_step_behind_still_recovers(self):
        # Positive control: an anchor that lags the journal by one
        # event (crash after journal fsync, before anchor write)
        # but sits ON the journal's chain must still load, and the
        # anchor re-advances to the witnessed tip.
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            registry = ULIDRegistry(d)
            MonotonicULIDIssuer(registry).issue()
            anchor_path = _anchor_of(d, ".ulid-anchor.json")
            anchor = _read_json(anchor_path)
            lines = (d / "ulid_registry.journal.jsonl") \
                .read_text(encoding="utf-8").splitlines()
            init_event = json.loads(lines[0])
            anchor["seq"] = 0
            anchor["tip"] = init_event["hash"]
            anchor_path.write_text(json.dumps(anchor),
                                   encoding="utf-8")
            reloaded = ULIDRegistry(d)
            self.assertIsNotNone(reloaded)
            advanced = _read_json(anchor_path)
            self.assertEqual(advanced["seq"], 1)


class AlternateHistorySwapRevisionTest(unittest.TestCase):
    """Her repro applied to the revision issuer."""

    def test_same_seq_different_tip_swap_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            issuer = StoredRevisionIssuer(d)
            self.assertEqual(issuer.issue("record-A"), 1)
            anchor_path = _anchor_of(d, ".revision-anchor.json")
            anchor = _read_json(anchor_path)
            self.assertEqual(anchor["seq"], 1)
            anchor_bytes_before = anchor_path.read_bytes()
            registry_id = anchor["registry_id"]
            init = {"seq": 0, "type": "init",
                    "registry_id": registry_id, "prev": None}
            init["hash"] = rev_event_hash(init)
            issue = {"seq": 1, "type": "issue",
                     "prev": init["hash"], "record_id": "record-B",
                     "value": 1}
            issue["hash"] = rev_event_hash(issue)
            journal_alt = "".join(
                json.dumps(e, ensure_ascii=False, sort_keys=True)
                + "\n" for e in (init, issue))
            snapshot_alt = {
                "format": "revision-state/2",
                "registry_id": registry_id, "journal_seq": 1,
                "journal_tip": issue["hash"],
                "records": {"record-B": {"last_issued": 1,
                                         "deleted": False}}}
            d2 = tmp / "witness-free"
            d2.mkdir()
            (d2 / "revision_state.journal.jsonl").write_text(
                journal_alt, encoding="utf-8")
            (d2 / "revision_state.json").write_text(
                json.dumps(snapshot_alt, ensure_ascii=False,
                           indent=1), encoding="utf-8")
            # F024-01 CONTRACT CHANGE, as in the ULID control
            # above: the chain is given its own MATCHING anchor;
            # an anchorless initialized state is no longer
            # adopted (StateLostError).
            elsewhere = tmp / "elsewhere.revision-anchor.json"
            elsewhere.write_text(json.dumps(
                {"format": "issuance-anchor/1",
                 "kind": "revision-state",
                 "registry_id": registry_id, "seq": 1,
                 "tip": issue["hash"]}), encoding="utf-8")
            free = StoredRevisionIssuer(d2, anchor_path=elsewhere)
            self.assertEqual(free.last_issued("record-B"), 1)
            (d / "revision_state.journal.jsonl").write_text(
                journal_alt, encoding="utf-8")
            (d / "revision_state.json").write_text(
                json.dumps(snapshot_alt, ensure_ascii=False,
                           indent=1), encoding="utf-8")
            with self.assertRaises(RevCorrupted):
                StoredRevisionIssuer(d)
            self.assertEqual(anchor_path.read_bytes(),
                             anchor_bytes_before)
            with self.assertRaises(RevCorrupted):
                StoredRevisionIssuer(d)


# ------------------------------------------------------------- F021-02 --

class RestoreRaceInjectionTest(unittest.TestCase):
    def test_ulid_restore_refuses_competing_initialization(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            src = tmp / "src"
            backup = tmp / "backup"
            registry = ULIDRegistry(src)
            source_value = MonotonicULIDIssuer(registry).issue()
            registry.create_backup(backup)
            tgt = tmp / "tgt"
            competitor = {}

            def competing_init():
                rival = ULIDRegistry(tgt)
                competitor["value"] = \
                    MonotonicULIDIssuer(rival).issue()

            with self.assertRaises(StateRestoreError):
                ULIDRegistry.restore(tgt, backup,
                                     _pre_lock_hook=competing_init)
            # The competing registry is intact and unrestored-over.
            survivor = ULIDRegistry(tgt)
            self.assertTrue(survivor.contains(competitor["value"]))
            self.assertFalse(survivor.contains(source_value))

    def test_revision_restore_refuses_competing_initialization(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            src = tmp / "src"
            backup = tmp / "backup"
            issuer = StoredRevisionIssuer(src)
            self.assertEqual(issuer.issue("rec"), 1)
            issuer.create_backup(backup)
            tgt = tmp / "tgt"

            def competing_init():
                rival = StoredRevisionIssuer(tgt)
                rival.issue("competitor")

            with self.assertRaises(RevRestore):
                StoredRevisionIssuer.restore(
                    tgt, backup, _pre_lock_hook=competing_init)
            survivor = StoredRevisionIssuer(tgt)
            self.assertEqual(survivor.last_issued("competitor"), 1)
            self.assertEqual(survivor.last_issued("rec"), 0)


# ------------------------------------------------------------- F021-03 --

class BackupMarkerAndAnchorLocationTest(unittest.TestCase):
    def test_ulid_corrupt_backup_marker_json_fails_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            backup = tmp / "backup"
            registry = ULIDRegistry(d)
            MonotonicULIDIssuer(registry).issue()
            registry.create_backup(backup)
            # F024-02 contract change (layout only): components
            # live in the CURRENT generation directory.
            (_published_set(backup)
             / "ulid_registry.initialized").write_text(
                "{ this is not json", encoding="utf-8")
            (d / "ulid_registry.json").unlink()
            with self.assertRaises(StateCorruptedError):
                ULIDRegistry.restore(d, backup)
            # Nothing was written into the target.
            self.assertFalse((d / "ulid_registry.json").exists())

    def test_revision_corrupt_backup_marker_json_fails_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            backup = tmp / "backup"
            issuer = StoredRevisionIssuer(d)
            issuer.issue("rec")
            issuer.create_backup(backup)
            # F024-02 contract change (layout only), as above.
            (_published_set(backup)
             / "revision_state.initialized").write_text(
                "{ this is not json", encoding="utf-8")
            (d / "revision_state.json").unlink()
            with self.assertRaises(RevCorrupted):
                StoredRevisionIssuer.restore(d, backup)
            self.assertFalse((d / "revision_state.json").exists())

    def test_anchor_path_inside_state_directory_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            with self.assertRaises(ValueError):
                ULIDRegistry(d, anchor_path=d / "anchor.json")
            with self.assertRaises(ValueError):
                ULIDRegistry(d,
                             anchor_path=d / "sub" / "anchor.json")
            with self.assertRaises(ValueError):
                StoredRevisionIssuer(d, anchor_path=d / "a.json")
            src = tmp / "src"
            backup = tmp / "backup"
            registry = ULIDRegistry(src)
            registry.create_backup(backup)
            with self.assertRaises(ValueError):
                ULIDRegistry.restore(tmp / "tgt", backup,
                                     anchor_path=tmp / "tgt"
                                     / "anchor.json")


# ------------------------------------------------------------- F021-04 --

class ApiInputValidationTest(unittest.TestCase):
    def test_register_rejects_non_ulid_and_journal_is_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "live"
            registry = ULIDRegistry(d)
            kept = MonotonicULIDIssuer(registry).issue()
            journal_before = (d / "ulid_registry.journal.jsonl") \
                .read_bytes()
            for bad in ("not-a-ulid", "", 42, None, ["x"]):
                with self.assertRaises(ValueError):
                    registry.register(bad)
                with self.assertRaises(ValueError):
                    registry.mark_deleted(bad)
            self.assertEqual(
                (d / "ulid_registry.journal.jsonl").read_bytes(),
                journal_before)
            # Restart is healthy (the API no longer corrupts its
            # own journal) and the valid value is intact.
            reloaded = ULIDRegistry(d)
            self.assertTrue(reloaded.contains(kept))
            self.assertFalse(reloaded.register(kept))

    def test_issue_rejects_non_string_and_journal_is_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "live"
            issuer = StoredRevisionIssuer(d)
            self.assertEqual(issuer.issue("rec"), 1)
            journal_before = (d / "revision_state.journal.jsonl") \
                .read_bytes()
            for bad in (42, None, "", "   ", ["rec"]):
                with self.assertRaises(ValueError):
                    issuer.issue(bad)
                with self.assertRaises(ValueError):
                    issuer.mark_deleted(bad)
            self.assertEqual(
                (d / "revision_state.journal.jsonl").read_bytes(),
                journal_before)
            reloaded = StoredRevisionIssuer(d)
            self.assertEqual(reloaded.issue("rec"), 2)


# ------------------------------------------------------------- F021-05 --

class PartialApplicabilityIdentityTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.body = self.dir / "body.txt"
        self.body.write_bytes(b"parent body v1")
        self.sha = hashlib.sha256(b"parent body v1").hexdigest()
        st = os.stat(self.body)
        self.identity = (st.st_dev, st.st_ino)
        other = self.dir / "other.txt"
        other.write_bytes(b"unrelated")
        ost = os.stat(other)
        self.other_identity = (ost.st_dev, ost.st_ino)

    def test_matching_identity_and_hash_applies(self):
        result = check_partial_applicability(
            self.body, self.sha, expected_identity=self.identity)
        self.assertEqual(result.status, "OK")
        self.assertEqual(result.data, b"parent body v1")

    def test_mismatching_identity_is_stale_even_if_hash_matches(self):
        result = check_partial_applicability(
            self.body, self.sha,
            expected_identity=self.other_identity)
        self.assertEqual(result.status, "STALE")
        self.assertIsNone(result.data)

    def test_matching_identity_changed_body_is_stale(self):
        result = check_partial_applicability(
            self.body, "0" * 64, expected_identity=self.identity)
        self.assertEqual(result.status, "STALE")
        self.assertIsNone(result.data)


if __name__ == "__main__":
    unittest.main()
