"""F024 regression tests for the design-review audit.

Her two top-priority reproduced defects, encoded adversarially:

  * F024-01: the anchor-recreation semantics left over from the
    F023 round (OPEN_ISSUES item 29) extended to the anchor
    itself: delete the anchor, roll the journal and snapshot
    back to an older point, and a fresh instance ADOPTED the old
    history as the latest and re-created the anchor at the old
    seq. An initialized state whose anchor is missing is now
    StateLostError -- the anchor is never rebuilt from the local
    journal, and marker repair is permitted only with a matching
    anchor in place. A crashed FIRST initialization is
    distinguished by an initialization-intent record persisted
    outside the state directory (alongside the anchor) before
    the first state file is written and cleared when
    initialization completes; recovery is allowed only while the
    intent exists, names the journal's registry, and the journal
    holds nothing past its init event.
    [F025-01 SUPERSESSION: the intent mechanism was REMOVED by
    her review R25 ruling -- its authenticity was forgeable. The two
    intent-recovery tests below are marked CONTRACT CHANGED and
    now assert StateLostError for the same states. The remaining
    intent tests assert invariants that hold unchanged (an
    anchorless issued state is StateLostError with or without a
    stray intent file; no intent file exists after a normal
    initialization).]
  * F024-02: the F023-03 backup publish was two renames (old set
    aside, new set in), not one atomic operation: a failure
    between them left NO backup at the destination. Publishing
    is now a generation scheme: immutable generation directories
    under the backup root, published by atomically updating a
    CURRENT pointer as the final step; publishing never deletes
    or moves old generations, and restore() reads exactly the
    generation CURRENT names.
    [F026-01 SUPERSESSION: publication was reordered (witness
    -> rename -> CURRENT) and a final-named generation beyond
    the witness became a contradiction, not residue. Four tests
    below are marked CONTRACT CHANGED: the two
    crash-before-CURRENT-update tests now assert the boundary-2
    Fail Closed outcome, and the two follows-CURRENT-only tests
    now assert refusal when a stray final-named generation
    outruns the witness.]
"""
import json
import shutil
import tempfile
import threading
import unittest
from pathlib import Path

from revision_issuance import (StateCorruptedError as RevCorrupted,
                               StateLostError as RevLost,
                               StateRestoreError as RevRestore,
                               StoredRevisionIssuer)
from revision_issuance import _components_digest as \
    rev_components_digest
from revision_issuance import _event_hash as rev_event_hash
from ulid_issuance import (MonotonicULIDIssuer, StateCorruptedError,
                           StateLostError, StateRestoreError,
                           ULIDRegistry)
from ulid_issuance import _components_digest as \
    ulid_components_digest
from ulid_issuance import _event_hash as ulid_event_hash


def _anchor_of(directory, suffix):
    directory = Path(directory)
    return directory.parent / (directory.name + suffix)


def _intent_of(directory, suffix):
    anchor = _anchor_of(directory, suffix)
    return anchor.with_name(anchor.name + ".intent.json")


def _read_json(path):
    with Path(path).open(encoding="utf-8") as f:
        return json.load(f)


def _write_intent(directory, suffix, kind, registry_id):
    intent = _intent_of(directory, suffix)
    intent.write_text(json.dumps(
        {"format": "issuance-intent/1", "kind": kind,
         "registry_id": registry_id,
         "created_at": "2030-01-04T00:00:00+09:00"}),
        encoding="utf-8")
    return intent


def _published_set(backup_root):
    return backup_root / (backup_root / "CURRENT") \
        .read_text(encoding="utf-8").strip()


def _write_high_water(backup_root, gen_dir, kind):
    """Write the F025-02 high-water witness for a hand-assembled
    backup root, matching gen_dir's backup meta.

    Since F025-02, restore() believes CURRENT only when the
    independent out-of-root record agrees with it; a bare
    CURRENT + generation-directory copy is unverifiable BY
    DESIGN. Tests that assemble a root by hand must therefore
    supply the witness a real publication would have written.

    FORMAT ALIGNMENT (F032, not a contract change): the real
    witness format is now issuance-backup-high-water/2 -- it
    additionally binds components_sha256, the digest of the
    generation's four component byte strings, computed here
    with the issuing module's own _components_digest over
    gen_dir's files, exactly as a real publication computes
    it over its validated staged bytes. This helper's
    contract -- "supply the witness a real publication
    would have written" -- and both call-site tests'
    expectations (a hand-assembled root carrying a proper
    witness restores) are unchanged; only the written
    format follows the modules' current one.
    """
    backup_root = Path(backup_root)
    gen_dir = Path(gen_dir)
    meta = _read_json(gen_dir / "backup_meta.json")
    number = int(gen_dir.name.rsplit("-", 1)[1])
    if kind == "ulid-registry":
        names = ("ulid_registry.journal.jsonl",
                 "ulid_registry.json",
                 "ulid_registry.initialized",
                 "backup_meta.json")
        digest = ulid_components_digest(
            {n: (gen_dir / n).read_bytes() for n in names})
    else:
        names = ("revision_state.journal.jsonl",
                 "revision_state.json",
                 "revision_state.initialized",
                 "backup_meta.json")
        digest = rev_components_digest(
            {n: (gen_dir / n).read_bytes() for n in names})
    hw = backup_root.parent / (
        backup_root.name + ".published-high-water.json")
    hw.write_text(json.dumps(
        {"format": "issuance-backup-high-water/2", "kind": kind,
         "registry_id": meta["registry_id"],
         "generation_number": number,
         "journal_seq": meta["generation"],
         "journal_tip": meta["journal_tip"],
         "components_sha256": digest}),
        encoding="utf-8")
    return hw


def _genesis_ulid(registry_id):
    init = {"seq": 0, "type": "init", "registry_id": registry_id,
            "prev": None}
    init["hash"] = ulid_event_hash(init)
    journal = json.dumps(init, ensure_ascii=False,
                         sort_keys=True) + "\n"
    snapshot = {"format": "ulid-registry/2",
                "registry_id": registry_id, "journal_seq": 0,
                "journal_tip": init["hash"], "issued": [],
                "tombstones": []}
    return journal, snapshot


def _genesis_revision(registry_id):
    init = {"seq": 0, "type": "init", "registry_id": registry_id,
            "prev": None}
    init["hash"] = rev_event_hash(init)
    journal = json.dumps(init, ensure_ascii=False,
                         sort_keys=True) + "\n"
    snapshot = {"format": "revision-state/2",
                "registry_id": registry_id, "journal_seq": 0,
                "journal_tip": init["hash"], "records": {}}
    return journal, snapshot


# ------------------------------------------------------------- F024-01 --

class AnchorLossULIDTest(unittest.TestCase):
    """Her F024-01 repro, step for step, for the ULID registry."""

    def test_anchor_deletion_plus_rollback_is_state_lost(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            registry = ULIDRegistry(d)
            issuer = MonotonicULIDIssuer(registry)
            # Step 2: issue ID A. Step 3: save the state set.
            kept_a = issuer.issue()
            journal_a = (d / "ulid_registry.journal.jsonl") \
                .read_bytes()
            state_a = (d / "ulid_registry.json").read_bytes()
            # Step 4: issue ID B.
            kept_b = issuer.issue()
            anchor_path = _anchor_of(d, ".ulid-anchor.json")
            self.assertEqual(_read_json(anchor_path)["seq"], 2)
            # Step 5: delete the anchor. Step 6: roll the local
            # journal + snapshot back to the A point.
            anchor_path.unlink()
            (d / "ulid_registry.journal.jsonl").write_bytes(
                journal_a)
            (d / "ulid_registry.json").write_bytes(state_a)
            # Step 7: a fresh instance must NOT adopt the old
            # history as the latest.
            with self.assertRaises(StateLostError):
                ULIDRegistry(d)
            # The anchor must NOT have been re-created from the
            # rolled-back journal, and the refusal is stable.
            self.assertFalse(anchor_path.exists())
            with self.assertRaises(StateLostError):
                ULIDRegistry(d)
            self.assertFalse(anchor_path.exists())

    def test_anchor_deletion_with_intact_journal_is_state_lost(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            registry = ULIDRegistry(d)
            kept = MonotonicULIDIssuer(registry).issue()
            self.assertTrue(registry.contains(kept))  # warm cache
            anchor_path = _anchor_of(d, ".ulid-anchor.json")
            anchor_path.unlink()
            # The LIVE instance detects it too (the cache key's
            # anchor component is gone, full verification runs,
            # and the anchorless state fails closed).
            with self.assertRaises(StateLostError):
                registry.contains(kept)
            with self.assertRaises(StateLostError):
                ULIDRegistry(d)
            self.assertFalse(anchor_path.exists())

    def test_intent_recovery_journal_and_snapshot(self):
        # CONTRACT CHANGED (F025-01, her ruling): under F024-01
        # this state -- a crash during first initialization AFTER
        # the journal and snapshot were written but BEFORE the
        # marker and anchor, intent present, genesis-only journal
        # -- was auto-recovered to a completed initialization.
        # Her F025-01 repro showed an intent's authenticity is
        # forgeable (rollback to genesis + retro-fitted intent),
        # so the mechanism is REMOVED. OLD expectation: recovery
        # completes init, the intent is consumed, an anchor is
        # created at seq 0 and issuance works. NEW expectation:
        # StateLostError; the intent file is never consulted and
        # remains on disk inert; no anchor is created.
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            d.mkdir()
            registry_id = "ab" * 16
            journal, snapshot = _genesis_ulid(registry_id)
            (d / "ulid_registry.journal.jsonl").write_text(
                journal, encoding="utf-8")
            (d / "ulid_registry.json").write_text(
                json.dumps(snapshot, ensure_ascii=False, indent=1),
                encoding="utf-8")
            intent = _write_intent(d, ".ulid-anchor.json",
                                   "ulid-registry", registry_id)
            with self.assertRaises(StateLostError):
                ULIDRegistry(d)
            self.assertTrue(intent.exists())  # inert, unconsumed
            self.assertFalse(
                _anchor_of(d, ".ulid-anchor.json").exists())
            self.assertFalse(
                (d / "ulid_registry.initialized").exists())

    def test_intent_recovery_journal_only(self):
        # CONTRACT CHANGED (F025-01, her ruling): a crash even
        # earlier -- only the genesis journal landed, intent
        # present. OLD expectation (F024-01): recovery completes
        # the initialization from the journal alone. NEW
        # expectation: StateLostError (journal evidence with no
        # anchor is never auto-recovered, first init included);
        # no state file is written and no anchor is created.
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            d.mkdir()
            registry_id = "cd" * 16
            journal, _ = _genesis_ulid(registry_id)
            (d / "ulid_registry.journal.jsonl").write_text(
                journal, encoding="utf-8")
            intent = _write_intent(d, ".ulid-anchor.json",
                                   "ulid-registry", registry_id)
            with self.assertRaises(StateLostError):
                ULIDRegistry(d)
            self.assertTrue(intent.exists())  # inert, unconsumed
            self.assertFalse((d / "ulid_registry.json").exists())
            self.assertFalse(
                _anchor_of(d, ".ulid-anchor.json").exists())

    def test_intent_does_not_authorize_recovery_after_issuance(self):
        # An intent record cannot resurrect an anchor for a
        # registry that COMPLETED initialization and issued:
        # the journal holds an issue event, so the intent
        # contract does not apply.
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            registry = ULIDRegistry(d)
            MonotonicULIDIssuer(registry).issue()
            anchor_path = _anchor_of(d, ".ulid-anchor.json")
            registry_id = _read_json(anchor_path)["registry_id"]
            anchor_path.unlink()
            _write_intent(d, ".ulid-anchor.json", "ulid-registry",
                          registry_id)
            with self.assertRaises(StateLostError):
                ULIDRegistry(d)
            self.assertFalse(anchor_path.exists())

    def test_intent_for_another_registry_does_not_authorize(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            d.mkdir()
            registry_id = "ef" * 16
            journal, snapshot = _genesis_ulid(registry_id)
            (d / "ulid_registry.journal.jsonl").write_text(
                journal, encoding="utf-8")
            (d / "ulid_registry.json").write_text(
                json.dumps(snapshot, ensure_ascii=False, indent=1),
                encoding="utf-8")
            _write_intent(d, ".ulid-anchor.json", "ulid-registry",
                          "00" * 16)
            with self.assertRaises(StateLostError):
                ULIDRegistry(d)
            self.assertFalse(
                _anchor_of(d, ".ulid-anchor.json").exists())

    def test_anchorless_state_without_intent_is_state_lost(self):
        # The pre-F024 "witness-free" shape: genesis journal +
        # snapshot, no marker, no anchor, NO intent. It used to
        # be adopted; it is indistinguishable from an initialized
        # registry whose anchor and marker were deleted.
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            d.mkdir()
            journal, snapshot = _genesis_ulid("12" * 16)
            (d / "ulid_registry.journal.jsonl").write_text(
                journal, encoding="utf-8")
            (d / "ulid_registry.json").write_text(
                json.dumps(snapshot, ensure_ascii=False, indent=1),
                encoding="utf-8")
            with self.assertRaises(StateLostError):
                ULIDRegistry(d)
            self.assertFalse(
                _anchor_of(d, ".ulid-anchor.json").exists())

    def test_intent_cleared_once_initialization_completes(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            ULIDRegistry(d)
            self.assertFalse(
                _intent_of(d, ".ulid-anchor.json").exists())
            self.assertTrue(
                _anchor_of(d, ".ulid-anchor.json").exists())

    def test_restore_refused_when_target_anchor_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            backup = tmp / "backup"
            registry = ULIDRegistry(d)
            MonotonicULIDIssuer(registry).issue()
            registry.create_backup(backup)
            # Standard loss PLUS anchor loss: the target's live
            # state is unverifiable, restore must not launder it.
            (d / "ulid_registry.json").unlink()
            _anchor_of(d, ".ulid-anchor.json").unlink()
            with self.assertRaises(StateRestoreError):
                ULIDRegistry.restore(d, backup)
            with self.assertRaises(StateLostError):
                ULIDRegistry(d)


class AnchorLossRevisionTest(unittest.TestCase):
    """Her F024-01 repro for the revision issuer, mirrored."""

    def test_anchor_deletion_plus_rollback_is_state_lost(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            issuer = StoredRevisionIssuer(d)
            self.assertEqual(issuer.issue("record-A"), 1)
            journal_a = (d / "revision_state.journal.jsonl") \
                .read_bytes()
            state_a = (d / "revision_state.json").read_bytes()
            self.assertEqual(issuer.issue("record-A"), 2)
            anchor_path = _anchor_of(d, ".revision-anchor.json")
            self.assertEqual(_read_json(anchor_path)["seq"], 2)
            anchor_path.unlink()
            (d / "revision_state.journal.jsonl").write_bytes(
                journal_a)
            (d / "revision_state.json").write_bytes(state_a)
            with self.assertRaises(RevLost):
                StoredRevisionIssuer(d)
            self.assertFalse(anchor_path.exists())
            with self.assertRaises(RevLost):
                StoredRevisionIssuer(d)
            self.assertFalse(anchor_path.exists())

    def test_anchor_deletion_with_intact_journal_is_state_lost(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            issuer = StoredRevisionIssuer(d)
            self.assertEqual(issuer.issue("record-A"), 1)
            self.assertEqual(issuer.last_issued("record-A"), 1)
            anchor_path = _anchor_of(d, ".revision-anchor.json")
            anchor_path.unlink()
            with self.assertRaises(RevLost):
                issuer.last_issued("record-A")
            with self.assertRaises(RevLost):
                StoredRevisionIssuer(d)
            self.assertFalse(anchor_path.exists())

    def test_intent_recovery_journal_and_snapshot(self):
        # CONTRACT CHANGED (F025-01, her ruling): OLD expectation
        # (F024-01) -- the genesis journal + snapshot + intent
        # state was auto-recovered to a completed initialization
        # (intent consumed, anchor created, issuance works). NEW
        # expectation: the intent mechanism is removed, so the
        # same state is StateLostError; the intent file remains
        # inert and no anchor is created. See the ULID mirror.
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            d.mkdir()
            registry_id = "ab" * 16
            journal, snapshot = _genesis_revision(registry_id)
            (d / "revision_state.journal.jsonl").write_text(
                journal, encoding="utf-8")
            (d / "revision_state.json").write_text(
                json.dumps(snapshot, ensure_ascii=False, indent=1),
                encoding="utf-8")
            intent = _write_intent(d, ".revision-anchor.json",
                                   "revision-state", registry_id)
            with self.assertRaises(RevLost):
                StoredRevisionIssuer(d)
            self.assertTrue(intent.exists())  # inert, unconsumed
            self.assertFalse(
                _anchor_of(d, ".revision-anchor.json").exists())
            self.assertFalse(
                (d / "revision_state.initialized").exists())

    def test_intent_recovery_journal_only(self):
        # CONTRACT CHANGED (F025-01, her ruling): OLD expectation
        # (F024-01) -- recovery completed the initialization from
        # the genesis journal alone. NEW expectation:
        # StateLostError; no state file is written, no anchor is
        # created, the intent file is never consulted.
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            d.mkdir()
            registry_id = "cd" * 16
            journal, _ = _genesis_revision(registry_id)
            (d / "revision_state.journal.jsonl").write_text(
                journal, encoding="utf-8")
            intent = _write_intent(d, ".revision-anchor.json",
                                   "revision-state", registry_id)
            with self.assertRaises(RevLost):
                StoredRevisionIssuer(d)
            self.assertTrue(intent.exists())  # inert, unconsumed
            self.assertFalse((d / "revision_state.json").exists())
            self.assertFalse(
                _anchor_of(d, ".revision-anchor.json").exists())

    def test_intent_does_not_authorize_recovery_after_issuance(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            issuer = StoredRevisionIssuer(d)
            self.assertEqual(issuer.issue("record-A"), 1)
            anchor_path = _anchor_of(d, ".revision-anchor.json")
            registry_id = _read_json(anchor_path)["registry_id"]
            anchor_path.unlink()
            _write_intent(d, ".revision-anchor.json",
                          "revision-state", registry_id)
            with self.assertRaises(RevLost):
                StoredRevisionIssuer(d)
            self.assertFalse(anchor_path.exists())

    def test_intent_for_another_registry_does_not_authorize(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            d.mkdir()
            registry_id = "ef" * 16
            journal, snapshot = _genesis_revision(registry_id)
            (d / "revision_state.journal.jsonl").write_text(
                journal, encoding="utf-8")
            (d / "revision_state.json").write_text(
                json.dumps(snapshot, ensure_ascii=False, indent=1),
                encoding="utf-8")
            _write_intent(d, ".revision-anchor.json",
                          "revision-state", "00" * 16)
            with self.assertRaises(RevLost):
                StoredRevisionIssuer(d)
            self.assertFalse(
                _anchor_of(d, ".revision-anchor.json").exists())

    def test_anchorless_state_without_intent_is_state_lost(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            d.mkdir()
            journal, snapshot = _genesis_revision("12" * 16)
            (d / "revision_state.journal.jsonl").write_text(
                journal, encoding="utf-8")
            (d / "revision_state.json").write_text(
                json.dumps(snapshot, ensure_ascii=False, indent=1),
                encoding="utf-8")
            with self.assertRaises(RevLost):
                StoredRevisionIssuer(d)
            self.assertFalse(
                _anchor_of(d, ".revision-anchor.json").exists())

    def test_intent_cleared_once_initialization_completes(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            StoredRevisionIssuer(d)
            self.assertFalse(
                _intent_of(d, ".revision-anchor.json").exists())
            self.assertTrue(
                _anchor_of(d, ".revision-anchor.json").exists())

    def test_restore_refused_when_target_anchor_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            backup = tmp / "backup"
            issuer = StoredRevisionIssuer(d)
            self.assertEqual(issuer.issue("record-A"), 1)
            issuer.create_backup(backup)
            (d / "revision_state.json").unlink()
            _anchor_of(d, ".revision-anchor.json").unlink()
            with self.assertRaises(RevRestore):
                StoredRevisionIssuer.restore(d, backup)
            with self.assertRaises(RevLost):
                StoredRevisionIssuer(d)


# ------------------------------------------------------------- F024-02 --

class BackupGenerationULIDTest(unittest.TestCase):
    """Her F024-02 failure injection, on the generation scheme."""

    def test_crash_before_current_update_keeps_previous(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            root = tmp / "backup"
            registry = ULIDRegistry(d)
            issuer = MonotonicULIDIssuer(registry)
            first = issuer.issue()
            registry.create_backup(root)
            self.assertEqual(
                (root / "CURRENT").read_text(encoding="utf-8")
                .strip(), "generation-000001")
            second = issuer.issue()

            def fail_before_pointer():
                raise RuntimeError("injected: crash after the "
                                   "generation dir was placed, "
                                   "before the CURRENT update")

            with self.assertRaises(RuntimeError):
                registry.create_backup(
                    root, _publish_hook=fail_before_pointer)
            # CONTRACT CHANGED (F026-01): the publication order
            # is now witness -> rename -> CURRENT, so at this
            # seam the high-water witness ALREADY claims
            # generation 2 while CURRENT still names
            # generation 1. That is P2-BK-01 boundary (2): a
            # detectable contradiction, Fail Closed -- the old
            # generation's files remain on disk, but "the files
            # remain" is NOT "the old generation is restorable".
            # OLD (F024/F025 order: rename -> witness ->
            # CURRENT): CURRENT unchanged, the placed set was
            # unpublished residue, the previous generation
            # stayed restorable, and a later publish proceeded
            # as generation-000003.
            # NEW: CURRENT is byte-unchanged and generation 2
            # is placed, but BOTH restore and create_backup
            # refuse (StateCorruptedError), nothing is
            # auto-repaired, and resolution is the documented
            # human procedure only.
            self.assertEqual(
                (root / "CURRENT").read_text(encoding="utf-8")
                .strip(), "generation-000001")
            self.assertTrue((root / "generation-000002").is_dir())
            hw_path = root.parent / (
                root.name + ".published-high-water.json")
            self.assertEqual(
                _read_json(hw_path)["generation_number"], 2)
            with self.assertRaises(StateCorruptedError):
                ULIDRegistry.restore(tmp / "tgt", root)
            with self.assertRaises(StateCorruptedError):
                registry.create_backup(root)
            # No auto-repair: neither file moved, no new
            # generation appeared.
            self.assertEqual(
                (root / "CURRENT").read_text(encoding="utf-8")
                .strip(), "generation-000001")
            self.assertEqual(
                _read_json(hw_path)["generation_number"], 2)
            self.assertFalse((root / "generation-000003").exists())

    def test_publish_never_deletes_old_generations(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            root = tmp / "backup"
            registry = ULIDRegistry(d)
            issuer = MonotonicULIDIssuer(registry)
            values = []
            gen1_bytes = None
            for i in range(3):
                values.append(issuer.issue())
                registry.create_backup(root)
                if i == 0:
                    gen1 = root / "generation-000001"
                    gen1_bytes = {
                        p.name: p.read_bytes()
                        for p in gen1.iterdir()}
            for name in ("generation-000001", "generation-000002",
                         "generation-000003"):
                self.assertTrue((root / name).is_dir())
            # The first generation is byte-identical after two
            # more publishes: never moved, never rewritten.
            self.assertEqual(
                {p.name: p.read_bytes()
                 for p in (root / "generation-000001").iterdir()},
                gen1_bytes)
            self.assertEqual(
                (root / "CURRENT").read_text(encoding="utf-8")
                .strip(), "generation-000003")
            restored = ULIDRegistry.restore(tmp / "tgt", root)
            for value in values:
                self.assertTrue(restored.contains(value))

    def test_restore_follows_current_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            root = tmp / "backup"
            registry = ULIDRegistry(d)
            kept = MonotonicULIDIssuer(registry).issue()
            registry.create_backup(root)
            # A stray, NEWER-numbered generation directory
            # holding a complete valid set of ANOTHER registry
            # (e.g. residue of an interrupted publish) must be
            # ignored: restore reads CURRENT's generation only.
            other_dir = tmp / "other"
            other_root = tmp / "other-backup"
            other = ULIDRegistry(other_dir)
            foreign = MonotonicULIDIssuer(other).issue()
            other.create_backup(other_root)
            stray = root / "generation-000099"
            shutil.copytree(_published_set(other_root), stray)
            # CONTRACT CHANGED (F026-01): a directory under a
            # FINAL generation name beyond the witness is no
            # longer dismissible as unpublished residue -- it
            # is indistinguishable from the leftover of a
            # CURRENT+witness rollback (her F026-01 repro is
            # exactly this shape), so verification fails closed
            # (rule (i)).
            # OLD: restore ignored the stray and read CURRENT's
            # generation only.
            # NEW: restore refuses with StateCorruptedError;
            # the stray is left untouched (it is evidence, and
            # deleting it is a human decision), and CURRENT /
            # the witness are unchanged.
            with self.assertRaises(StateCorruptedError):
                ULIDRegistry.restore(tmp / "tgt", root)
            self.assertTrue(stray.is_dir())  # left untouched
            self.assertEqual(
                (root / "CURRENT").read_text(encoding="utf-8")
                .strip(), "generation-000001")

    def test_concurrent_publish_leaves_only_valid_generations(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            root = tmp / "backup"
            registry = ULIDRegistry(d)
            kept = MonotonicULIDIssuer(registry).issue()
            other = ULIDRegistry(d)
            barrier = threading.Barrier(2)
            errors = []

            def run(reg):
                try:
                    barrier.wait(30)
                    reg.create_backup(root)
                except BaseException as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=run, args=(reg,))
                       for reg in (registry, other)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(30)
            self.assertEqual(errors, [])
            # Every published generation directory is a complete
            # valid set: point a scratch root's CURRENT at each
            # in turn and restore from it.
            generations = sorted(
                p for p in root.iterdir()
                if p.is_dir() and p.name.startswith("generation-"))
            self.assertTrue(generations)
            for i, gen_dir in enumerate(generations):
                scratch = tmp / ("scratch-%d" % i)
                scratch.mkdir()
                (scratch / "CURRENT").write_text(
                    gen_dir.name + "\n", encoding="utf-8")
                shutil.copytree(gen_dir, scratch / gen_dir.name)
                # CONTRACT CHANGED (F025-02): a hand-assembled
                # root must also carry the independent high-water
                # witness for its CURRENT, or restore() refuses
                # it as unproven -- the assertion below (each
                # published generation is a complete restorable
                # set) is unchanged.
                _write_high_water(scratch, scratch / gen_dir.name,
                                  "ulid-registry")
                restored = ULIDRegistry.restore(
                    tmp / ("tgt-%d" % i), scratch)
                self.assertTrue(restored.contains(kept))
            restored = ULIDRegistry.restore(tmp / "tgt", root)
            self.assertTrue(restored.contains(kept))

    def test_root_without_current_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            registry = ULIDRegistry(d)
            MonotonicULIDIssuer(registry).issue()
            empty = tmp / "empty-root"
            empty.mkdir()
            with self.assertRaises(StateCorruptedError):
                ULIDRegistry.restore(tmp / "tgt", empty)
            broken = tmp / "broken-root"
            broken.mkdir()
            (broken / "CURRENT").write_text(
                "generation-000007\n", encoding="utf-8")
            with self.assertRaises(StateCorruptedError):
                ULIDRegistry.restore(tmp / "tgt2", broken)


class BackupGenerationRevisionTest(unittest.TestCase):
    """Her F024-02 failure injection for the revision issuer."""

    def test_crash_before_current_update_keeps_previous(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            root = tmp / "backup"
            issuer = StoredRevisionIssuer(d)
            self.assertEqual(issuer.issue("rec"), 1)
            issuer.create_backup(root)
            self.assertEqual(
                (root / "CURRENT").read_text(encoding="utf-8")
                .strip(), "generation-000001")
            self.assertEqual(issuer.issue("rec"), 2)

            def fail_before_pointer():
                raise RuntimeError("injected crash before the "
                                   "CURRENT update")

            with self.assertRaises(RuntimeError):
                issuer.create_backup(
                    root, _publish_hook=fail_before_pointer)
            # CONTRACT CHANGED (F026-01): mirrored from the
            # ULID test above. At this seam the witness already
            # claims generation 2 while CURRENT still names
            # generation 1 -- P2-BK-01 boundary (2), Fail
            # Closed on both paths, no auto-repair.
            # OLD: previous generation restorable; a later
            # publish proceeded as generation-000003.
            # NEW: restore and create_backup both refuse
            # (StateCorruptedError); CURRENT and the witness
            # are byte-unchanged afterwards.
            self.assertEqual(
                (root / "CURRENT").read_text(encoding="utf-8")
                .strip(), "generation-000001")
            self.assertTrue((root / "generation-000002").is_dir())
            hw_path = root.parent / (
                root.name + ".published-high-water.json")
            self.assertEqual(
                _read_json(hw_path)["generation_number"], 2)
            with self.assertRaises(RevCorrupted):
                StoredRevisionIssuer.restore(tmp / "tgt", root)
            with self.assertRaises(RevCorrupted):
                issuer.create_backup(root)
            self.assertEqual(
                (root / "CURRENT").read_text(encoding="utf-8")
                .strip(), "generation-000001")
            self.assertEqual(
                _read_json(hw_path)["generation_number"], 2)
            self.assertFalse((root / "generation-000003").exists())

    def test_publish_never_deletes_old_generations(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            root = tmp / "backup"
            issuer = StoredRevisionIssuer(d)
            gen1_bytes = None
            for i in range(3):
                self.assertEqual(issuer.issue("rec"), i + 1)
                issuer.create_backup(root)
                if i == 0:
                    gen1 = root / "generation-000001"
                    gen1_bytes = {
                        p.name: p.read_bytes()
                        for p in gen1.iterdir()}
            for name in ("generation-000001", "generation-000002",
                         "generation-000003"):
                self.assertTrue((root / name).is_dir())
            self.assertEqual(
                {p.name: p.read_bytes()
                 for p in (root / "generation-000001").iterdir()},
                gen1_bytes)
            self.assertEqual(
                (root / "CURRENT").read_text(encoding="utf-8")
                .strip(), "generation-000003")
            restored = StoredRevisionIssuer.restore(
                tmp / "tgt", root)
            self.assertEqual(restored.last_issued("rec"), 3)

    def test_restore_follows_current_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            root = tmp / "backup"
            issuer = StoredRevisionIssuer(d)
            self.assertEqual(issuer.issue("rec"), 1)
            issuer.create_backup(root)
            other_dir = tmp / "other"
            other_root = tmp / "other-backup"
            other = StoredRevisionIssuer(other_dir)
            self.assertEqual(other.issue("foreign"), 1)
            other.create_backup(other_root)
            stray = root / "generation-000099"
            shutil.copytree(_published_set(other_root), stray)
            # CONTRACT CHANGED (F026-01): mirrored from the
            # ULID test above -- a final-named generation
            # beyond the witness is a contradiction (rule
            # (i)), not residue.
            # OLD: restore ignored the stray and read CURRENT's
            # generation only.
            # NEW: restore refuses with StateCorruptedError;
            # the stray is left untouched.
            with self.assertRaises(RevCorrupted):
                StoredRevisionIssuer.restore(tmp / "tgt", root)
            self.assertTrue(stray.is_dir())
            self.assertEqual(
                (root / "CURRENT").read_text(encoding="utf-8")
                .strip(), "generation-000001")

    def test_concurrent_publish_leaves_only_valid_generations(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            root = tmp / "backup"
            issuer = StoredRevisionIssuer(d)
            self.assertEqual(issuer.issue("rec"), 1)
            other = StoredRevisionIssuer(d)
            barrier = threading.Barrier(2)
            errors = []

            def run(iss):
                try:
                    barrier.wait(30)
                    iss.create_backup(root)
                except BaseException as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=run, args=(iss,))
                       for iss in (issuer, other)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(30)
            self.assertEqual(errors, [])
            generations = sorted(
                p for p in root.iterdir()
                if p.is_dir() and p.name.startswith("generation-"))
            self.assertTrue(generations)
            for i, gen_dir in enumerate(generations):
                scratch = tmp / ("scratch-%d" % i)
                scratch.mkdir()
                (scratch / "CURRENT").write_text(
                    gen_dir.name + "\n", encoding="utf-8")
                shutil.copytree(gen_dir, scratch / gen_dir.name)
                # CONTRACT CHANGED (F025-02): the hand-assembled
                # root must also carry the independent high-water
                # witness for its CURRENT (see the ULID mirror);
                # the completeness assertion is unchanged.
                _write_high_water(scratch, scratch / gen_dir.name,
                                  "revision-state")
                restored = StoredRevisionIssuer.restore(
                    tmp / ("tgt-%d" % i), scratch)
                self.assertEqual(restored.last_issued("rec"), 1)
            restored = StoredRevisionIssuer.restore(
                tmp / "tgt", root)
            self.assertEqual(restored.last_issued("rec"), 1)

    def test_root_without_current_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            issuer = StoredRevisionIssuer(d)
            self.assertEqual(issuer.issue("rec"), 1)
            empty = tmp / "empty-root"
            empty.mkdir()
            with self.assertRaises(RevCorrupted):
                StoredRevisionIssuer.restore(tmp / "tgt", empty)
            broken = tmp / "broken-root"
            broken.mkdir()
            (broken / "CURRENT").write_text(
                "generation-000007\n", encoding="utf-8")
            with self.assertRaises(RevCorrupted):
                StoredRevisionIssuer.restore(tmp / "tgt2", broken)


if __name__ == "__main__":
    unittest.main()
