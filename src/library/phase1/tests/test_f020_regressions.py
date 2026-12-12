"""F020 regression tests for the design-review audit.

  * F020-01 issuance rollback via restore -> journal + anchor
    redesign: latest-backup restore, old-backup refusal,
    whole-directory loss, file-level rollback, crash recovery.
  * F020-02 schema type validation: her 9 reproduced inputs.
  * F020-03 D5 timestamp binding: sha256 and checked_at from one
    ConsistentRead.
  * F020-04 deleted-record terminal contract.
  * F020-05 definition consistency: schema_v2.json (JSON Schema)
    vs schema_v2.py (allowlists + TYPE_TABLE) definition diff.
  * R017-04 parts enforceable in Phase 1: non-regular file refusal
    and dev/inode binding between validation and open.
"""
import hashlib
import json
import os
import shutil
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path

import fixtures as fx
import schema_v2
from read_consistency import (create_in_place_parent_revision,
                              read_consistent)
from revision_issuance import (DeletedRecordError,
                               StateCorruptedError as RevCorrupted,
                               StateLostError as RevLost,
                               StateRestoreError as RevRestore,
                               StoredRevisionIssuer)
from schema_v2 import TYPE_TABLE, validate_index, validate_record_v2
from ulid_issuance import (MonotonicULIDIssuer,
                           StateCorruptedError, StateLostError,
                           StateRestoreError, ULIDRegistry)

PHASE1 = Path(__file__).resolve().parents[1]


def _published_set(backup_root):
    """The generation directory the backup root's CURRENT
    pointer names (F024-02 layout: published backup sets live in
    immutable generation directories under the root, not at the
    root itself)."""
    return backup_root / (backup_root / "CURRENT") \
        .read_text(encoding="utf-8").strip()


# ------------------------------------------------------------- F020-01 --

class RevisionRecoveryTest(unittest.TestCase):
    def test_latest_backup_restores_and_continues(self):
        # Her required independent test 1: normal restore from the
        # LATEST backup.
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "live"
            backup = Path(tmp) / "backup"
            issuer = StoredRevisionIssuer(d)
            self.assertEqual([issuer.issue("rec") for _ in range(3)],
                             [1, 2, 3])
            issuer.create_backup(backup)
            (d / "revision_state.json").unlink()
            with self.assertRaises(RevLost):
                StoredRevisionIssuer(d)
            restored = StoredRevisionIssuer.restore(d, backup)
            self.assertEqual(restored.last_issued("rec"), 3)
            self.assertEqual(restored.issue("rec"), 4)

    def test_old_backup_restore_refused(self):
        # Her required independent test 2 + her exact repro:
        # issue 1,2 -> backup -> issue 3 -> restore old backup.
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "live"
            backup = Path(tmp) / "backup"
            issuer = StoredRevisionIssuer(d)
            self.assertEqual(issuer.issue("rec"), 1)
            self.assertEqual(issuer.issue("rec"), 2)
            issuer.create_backup(backup)
            self.assertEqual(issuer.issue("rec"), 3)
            # (a) While live state exists, restore refuses to
            # overwrite it at all.
            with self.assertRaises(RevRestore):
                StoredRevisionIssuer.restore(d, backup)
            # (b) Even after the state file is lost, the anchor's
            # high-water mark (3) proves the generation-2 backup is
            # old: restore is refused, counters do NOT roll back.
            (d / "revision_state.json").unlink()
            with self.assertRaises(RevRestore):
                StoredRevisionIssuer.restore(d, backup)
            # With no provably-latest backup available, the issuer
            # stays UNAVAILABLE (F019-04 Fail Closed) instead of
            # restarting -- exactly the stop she required. That the
            # value 3 is never reissued once a latest backup IS
            # restored is proven by
            # test_latest_backup_restores_and_continues (next = 4).
            with self.assertRaises(RevLost):
                StoredRevisionIssuer(d)

    def test_whole_directory_loss_does_not_start_fresh(self):
        # Her required independent test 3: state file AND marker
        # AND journal all deleted with the directory; the anchor
        # outside the directory proves prior issuance.
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "live"
            issuer = StoredRevisionIssuer(d)
            issuer.issue("rec")
            issuer.issue("rec")
            anchor = Path(tmp) / "live.revision-anchor.json"
            self.assertTrue(anchor.exists())
            shutil.rmtree(d)
            with self.assertRaises(RevLost):
                StoredRevisionIssuer(d)

    def test_file_level_rollback_detected_by_anchor(self):
        # Replacing state+journal files with an older copy while
        # the anchor survives: construction must refuse (the anchor
        # proves issuance went further).
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "live"
            issuer = StoredRevisionIssuer(d)
            issuer.issue("rec")
            issuer.issue("rec")
            saved = Path(tmp) / "gen2"
            saved.mkdir()
            for name in ("revision_state.json",
                         "revision_state.journal.jsonl"):
                shutil.copy(d / name, saved / name)
            issuer.issue("rec")  # generation 3; anchor now at 3
            for name in ("revision_state.json",
                         "revision_state.journal.jsonl"):
                shutil.copy(saved / name, d / name)
            with self.assertRaises(RevLost):
                StoredRevisionIssuer(d)

    def test_crash_between_journal_and_snapshot_recovers(self):
        # Snapshot left one event behind the journal (crash after
        # the journal append, before the snapshot write): startup
        # replays the journal and recovers idempotently.
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "live"
            issuer = StoredRevisionIssuer(d)
            self.assertEqual(issuer.issue("rec"), 1)
            stale_snapshot = (d / "revision_state.json").read_bytes()
            self.assertEqual(issuer.issue("rec"), 2)
            (d / "revision_state.json").write_bytes(stale_snapshot)
            recovered = StoredRevisionIssuer(d)
            self.assertEqual(recovered.last_issued("rec"), 2)
            self.assertEqual(recovered.issue("rec"), 3)


class ULIDRecoveryTest(unittest.TestCase):
    def test_latest_backup_restores_and_continues(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "live"
            backup = Path(tmp) / "backup"
            registry = ULIDRegistry(d)
            issuer = MonotonicULIDIssuer(registry)
            kept = [issuer.issue() for _ in range(3)]
            registry.create_backup(backup)
            (d / "ulid_registry.json").unlink()
            restored = ULIDRegistry.restore(d, backup)
            for value in kept:
                self.assertTrue(restored.contains(value))
                self.assertFalse(restored.register(value))
            fresh = MonotonicULIDIssuer(restored).issue()
            self.assertNotIn(fresh, kept)

    def test_old_backup_cannot_forget_issued_ulid(self):
        # Her repro B: back up the EMPTY registry, issue one ULID,
        # lose the state file, restore the old backup -- previously
        # the issued ULID could then be re-registered. Now refused.
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "live"
            backup = Path(tmp) / "backup"
            registry = ULIDRegistry(d)
            registry.create_backup(backup)
            kept = MonotonicULIDIssuer(registry).issue()
            (d / "ulid_registry.json").unlink()
            with self.assertRaises(StateRestoreError):
                ULIDRegistry.restore(d, backup)
            # No provably-latest backup exists, so the registry
            # stays UNAVAILABLE rather than forgetting the issued
            # ULID (which a successful old restore would have
            # allowed to be re-registered).
            with self.assertRaises(StateLostError):
                ULIDRegistry(d)

    def test_whole_directory_loss_does_not_start_fresh(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "live"
            registry = ULIDRegistry(d)
            MonotonicULIDIssuer(registry).issue()
            anchor = Path(tmp) / "live.ulid-anchor.json"
            self.assertTrue(anchor.exists())
            shutil.rmtree(d)
            with self.assertRaises(StateLostError):
                ULIDRegistry(d)

    def test_restore_refuses_existing_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "live"
            backup = Path(tmp) / "backup"
            registry = ULIDRegistry(d)
            MonotonicULIDIssuer(registry).issue()
            registry.create_backup(backup)
            with self.assertRaises(StateRestoreError):
                ULIDRegistry.restore(d, backup)

    def test_backup_missing_marker_is_rejected(self):
        # Her note: the pre-F020 restore accepted a backup whose
        # initialized marker was missing. Integrity must be proven.
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "live"
            backup = Path(tmp) / "backup"
            registry = ULIDRegistry(d)
            MonotonicULIDIssuer(registry).issue()
            registry.create_backup(backup)
            # F024-02 contract change (layout only): the set's
            # components live in the CURRENT generation directory.
            (_published_set(backup)
             / "ulid_registry.initialized").unlink()
            (d / "ulid_registry.json").unlink()
            with self.assertRaises(StateCorruptedError):
                ULIDRegistry.restore(d, backup)

    def test_backup_missing_journal_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "live"
            backup = Path(tmp) / "backup"
            registry = ULIDRegistry(d)
            MonotonicULIDIssuer(registry).issue()
            registry.create_backup(backup)
            # F024-02 contract change (layout only), as above.
            (_published_set(backup)
             / "ulid_registry.journal.jsonl").unlink()
            (d / "ulid_registry.json").unlink()
            with self.assertRaises(StateCorruptedError):
                ULIDRegistry.restore(d, backup)


# ------------------------------------------------------------- F020-02 --

class SchemaTypeValidationTest(unittest.TestCase):
    """Each of her 9 reproduced inputs must now be rejected."""

    def _problems(self, record):
        kind, problems = validate_index(fx.index_v2([record]))
        self.assertEqual(kind, "v2")
        return problems

    def test_partial_records_null_rejected(self):
        record = fx.record_b_stored()
        record["partial_records"] = None
        self.assertTrue(self._problems(record))

    def test_partial_records_absent_is_fine(self):
        record = fx.record_b_stored()
        self.assertNotIn("partial_records", record)
        self.assertEqual(self._problems(record), [])
        record["partial_records"] = []
        self.assertEqual(self._problems(record), [])

    def test_source_resource_id_must_be_string(self):
        record = fx.record_a_none()
        record["source"]["resource_id"] = 42
        self.assertTrue(self._problems(record))

    def test_source_branch_must_be_string(self):
        record = fx.record_a_none()
        record["source"]["branch"] = []
        self.assertTrue(self._problems(record))

    def test_source_revision_must_be_string(self):
        record = fx.record_a_none()
        record["source"]["revision"] = {}
        self.assertTrue(self._problems(record))

    def test_source_optional_nulls_rejected_but_path_null_ok(self):
        for field in ("resource_id", "branch", "revision"):
            record = fx.record_a_none()
            record["source"][field] = None
            self.assertTrue(self._problems(record), field)
        record = fx.record_a_none()
        record["source"]["path"] = None  # definition admits null
        self.assertEqual(self._problems(record), [])

    def test_unclassified_rule_id_must_be_string_or_null(self):
        record = fx.record_a_none()
        record["classification"]["axes"]["owner"]["rule_id"] = 42
        self.assertTrue(self._problems(record))

    def test_byte_range_display_must_be_object(self):
        record = fx.record_b_stored()
        partial = fx.partial_stored()
        partial["source_range"]["display"] = 42
        record["partial_records"] = [partial]
        self.assertTrue(self._problems(record))
        partial2 = fx.partial_stored()
        partial2["source_range"]["display"] = {"label": "synthetic"}
        record["partial_records"] = [partial2]
        self.assertEqual(self._problems(record), [])

    def test_message_ids_empty_string_rejected(self):
        record = fx.record_b_stored()
        partial = fx.partial_stored()
        partial["source_range"] = {"type": "message_range",
                                   "message_ids": [""]}
        record["partial_records"] = [partial]
        self.assertTrue(self._problems(record))

    def test_whitespace_only_record_id_rejected(self):
        record = fx.record_a_none("   ")
        self.assertTrue(self._problems(record))

    def test_whitespace_only_store_locator_rejected(self):
        record = fx.record_b_stored()
        record["body"]["store_locator"] = "   "
        self.assertTrue(self._problems(record))

    def test_whitespace_only_other_locators_rejected(self):
        record = fx.record_a_none()
        record["body"]["source_locator"] = "  "
        self.assertTrue(self._problems(record))
        record = fx.record_b_in_place()
        record["body"]["locator"] = "\t "
        self.assertTrue(self._problems(record))
        record = fx.record_a_none()
        record["source"]["locator"] = "   "
        self.assertTrue(self._problems(record))


# ------------------------------------------------------------- F020-03 --

class ReadTimestampBindingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def test_ok_result_carries_tz_aware_completion_time(self):
        path = self.dir / "body.txt"
        path.write_bytes(b"payload")
        result = read_consistent(path)
        self.assertEqual(result.status, "OK")
        self.assertIsNotNone(result.read_completed_at)
        parsed = datetime.fromisoformat(result.read_completed_at)
        self.assertIsNotNone(parsed.tzinfo)

    def test_parent_revision_takes_hash_and_time_from_one_read(self):
        payload = b"parent body, stable"
        path = self.dir / "body.txt"
        path.write_bytes(payload)
        revision, result = create_in_place_parent_revision(path)
        self.assertEqual(result.status, "OK")
        self.assertEqual(revision["form"], "in_place")
        self.assertEqual(revision["sha256"],
                         hashlib.sha256(payload).hexdigest())
        # checked_at IS the read's own completion timestamp.
        self.assertEqual(revision["checked_at"],
                         result.read_completed_at)
        self.assertEqual(
            schema_v2.validate_parent_revision(revision), [])

    def test_pair_stays_bound_when_file_changes_between_attempts(self):
        path = self.dir / "body.txt"
        path.write_bytes(b"version-one")
        calls = {"n": 0}

        def mutate_once():
            calls["n"] += 1
            if calls["n"] == 1:
                path.write_bytes(b"version-two-is-final")

        revision, result = create_in_place_parent_revision(
            path, between_reads_hook=mutate_once)
        self.assertEqual(result.status, "OK")
        self.assertEqual(result.attempts, 2)
        # The pair describes the SECOND attempt's bytes -- the hash
        # and the timestamp were never taken from different reads.
        self.assertEqual(
            revision["sha256"],
            hashlib.sha256(b"version-two-is-final").hexdigest())
        self.assertEqual(revision["sha256"], result.sha256)
        self.assertEqual(revision["checked_at"],
                         result.read_completed_at)

    def test_no_revision_from_failed_read(self):
        revision, result = create_in_place_parent_revision(
            self.dir / "missing.txt")
        self.assertIsNone(revision)
        self.assertEqual(result.status, "UNAVAILABLE")


# ------------------------------------------------------------- F020-04 --

class DeletedTerminalContractTest(unittest.TestCase):
    def test_deleted_record_refuses_issue_forever(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            issuer = StoredRevisionIssuer(d)
            self.assertEqual(issuer.issue("rec-x"), 1)
            self.assertEqual(issuer.issue("rec-x"), 2)
            issuer.mark_deleted("rec-x")
            with self.assertRaises(DeletedRecordError):
                issuer.issue("rec-x")
            # The refusal survives a restart and the counter is
            # preserved as a tombstone -- never reused, never reset.
            issuer2 = StoredRevisionIssuer(d)
            self.assertTrue(issuer2.is_deleted("rec-x"))
            self.assertEqual(issuer2.last_issued("rec-x"), 2)
            with self.assertRaises(DeletedRecordError):
                issuer2.issue("rec-x")
            # Other records are unaffected.
            self.assertEqual(issuer2.issue("rec-y"), 1)

    def test_no_reregistration_api_exists(self):
        # F020-04 design choice, stated mechanically: Phase 1 has
        # no undelete / resurrect / re-register entry point at all.
        for name in ("undelete", "restore_record", "resurrect",
                     "reregister", "re_register", "revive"):
            self.assertFalse(hasattr(StoredRevisionIssuer, name),
                             name)

    def test_journal_holds_no_issue_after_delete(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            issuer = StoredRevisionIssuer(d)
            issuer.issue("rec-x")
            issuer.mark_deleted("rec-x")
            with self.assertRaises(DeletedRecordError):
                issuer.issue("rec-x")
            events = [(t, rid) for _, t, rid, _ in issuer.history()
                      if t in ("issue", "delete")]
            self.assertEqual(events, [("issue", "rec-x"),
                                      ("delete", "rec-x")])


# ------------------------------------------------------------- F020-05 --

def _json_level(doc, level):
    """Locate one level's property dict in schema_v2.json."""
    defs = doc["$defs"]
    if level == "envelope":
        return doc["properties"]
    if level in ("record", "source", "search", "classification",
                 "axis_entry", "partial_record"):
        return defs[level]["properties"]
    if level.startswith("body."):
        mode = level.split(".", 1)[1]
        for branch in defs["body"]["oneOf"]:
            if branch["properties"]["mode"].get("const") == mode:
                return branch["properties"]
    if level.startswith("parent_revision."):
        form = level.split(".", 1)[1]
        for branch in defs["parent_revision"]["oneOf"]:
            if branch["properties"]["form"].get("const") == form:
                return branch["properties"]
    if level.startswith("source_range."):
        rtype = level.split(".", 1)[1]
        for branch in defs["source_range"]["oneOf"]:
            if branch["properties"]["type"].get("const") == rtype:
                return branch["properties"]
    if level == "checkpoint" or level.startswith("checkpoint."):
        if level.startswith("checkpoint.start_trigger."):
            form = level.rsplit(".", 1)[1]
            for branch in defs["checkpoint_start_trigger"]["oneOf"]:
                ref = branch["$ref"].rsplit("/", 1)[1]
                if ref == "checkpoint_start_trigger_" + form:
                    return defs[ref]["properties"]
            raise KeyError(level)
        return defs[level.replace(".", "_")]["properties"]
    raise KeyError(level)


def _python_allowlists():
    return {
        "envelope": schema_v2.ENVELOPE_FIELDS,
        "record": schema_v2.RECORD_FIELDS,
        "source": schema_v2.SOURCE_FIELDS,
        "search": schema_v2.SEARCH_FIELDS,
        "classification": schema_v2.CLASSIFICATION_FIELDS,
        "axis_entry": schema_v2.AXIS_ENTRY_FIELDS,
        "partial_record": schema_v2.PARTIAL_RECORD_FIELDS,
        "body.none": schema_v2.BODY_FIELDS_BY_MODE["none"],
        "body.stored": schema_v2.BODY_FIELDS_BY_MODE["stored"],
        "body.in_place": schema_v2.BODY_FIELDS_BY_MODE["in_place"],
        "parent_revision.stored": {"form", "revision"},
        "parent_revision.in_place": {"form", "sha256", "checked_at"},
        **{"source_range." + k: v for k, v
           in schema_v2.SOURCE_RANGE_FIELDS_BY_TYPE.items()},
        "checkpoint": schema_v2.CHECKPOINT_FIELDS,
        "checkpoint.gate": schema_v2.CHECKPOINT_GATE_FIELDS,
        "checkpoint.condition": schema_v2.CHECKPOINT_CONDITION_FIELDS,
        "checkpoint.judgment": schema_v2.CHECKPOINT_JUDGMENT_FIELDS,
        "checkpoint.start_trigger.fixed":
            schema_v2.CHECKPOINT_TRIGGER_FIXED_FIELDS,
        "checkpoint.start_trigger.predecessor_completion":
            schema_v2.CHECKPOINT_TRIGGER_PRED_FIELDS,
        "checkpoint.source": schema_v2.CHECKPOINT_CONDITION_SOURCE_FIELDS,
    }


TOKEN_JSON_TYPES = {
    "string": "string",
    "nonblank-string": "string",
    "iso8601-with-tz": "string",
    "sha256-hex": "string",
    "ulid": "string",
    "string-or-null": ["string", "null"],
    "nonblank-string-or-null": ["string", "null"],
    "positive-int": "integer",
    "nonnegative-int": "integer",
    "array": "array",
    "array-of-string": "array",
    "array-of-nonblank-string": "array",
    "object": "object",
    "iso8601-with-tz-or-null": ["string", "null"],
    "positive-int-or-null": ["integer", "null"],
    "nonnegative-int-or-null": ["integer", "null"],
    "integer-or-null": ["integer", "null"],
    "enum-or-null": ["string", "null"],
    "object-or-null": ["object", "null"],
}


class DefinitionDiffTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.doc = json.loads((PHASE1 / "schema_v2.json")
                             .read_text(encoding="utf-8"))

    def test_json_is_declared_json_schema(self):
        self.assertIn("json-schema.org", self.doc["$schema"])
        self.assertIn("draft 2020-12",
                      self.doc["x-interpretation"]["nature"])
        self.assertTrue(self.doc["x-custom-constraints"])

    def test_field_sets_match_everywhere(self):
        allowlists = _python_allowlists()
        self.assertEqual(set(allowlists), set(TYPE_TABLE))
        for level, fields in allowlists.items():
            json_props = _json_level(self.doc, level)
            self.assertEqual(set(json_props), set(fields), level)
            self.assertEqual(set(TYPE_TABLE[level]), set(fields),
                             level)

    def test_type_tokens_match(self):
        for level, fields in TYPE_TABLE.items():
            json_props = _json_level(self.doc, level)
            for field, token in fields.items():
                prop = json_props[field]
                self.assertEqual(prop.get("x-py-type"), token,
                                 "%s.%s" % (level, field))

    def test_token_json_type_consistency(self):
        for level, fields in TYPE_TABLE.items():
            json_props = _json_level(self.doc, level)
            for field, token in fields.items():
                prop = json_props[field]
                if token == "enum":
                    self.assertTrue("enum" in prop or "const" in prop,
                                    "%s.%s" % (level, field))
                elif token == "provenance":
                    self.assertIn("$ref", prop)
                elif token in TOKEN_JSON_TYPES:
                    expected = TOKEN_JSON_TYPES[token]
                    if "type" in prop:
                        self.assertEqual(prop["type"], expected,
                                         "%s.%s" % (level, field))
                    elif "const" in prop:
                        # A const is a stronger form of the string
                        # type (e.g. schema_version, mode, form).
                        self.assertEqual(expected, "string",
                                         "%s.%s" % (level, field))
                        self.assertIsInstance(prop["const"], str)
                    else:
                        # A $ref property carries its type in the
                        # referenced definition.
                        self.assertIn("$ref", prop,
                                      "%s.%s" % (level, field))

    def test_body_branches_are_closed(self):
        # The pre-F020 file had body.additionalProperties as a
        # STRING. Now every branch is a real closed schema.
        for branch in self.doc["$defs"]["body"]["oneOf"]:
            self.assertIs(branch["additionalProperties"], False)

    def test_fixtures_pass_the_json_schema(self):
        try:
            import jsonschema
        except ImportError:
            self.skipTest("jsonschema package not available")
        validator_cls = jsonschema.validators.validator_for(
            self.doc)
        validator = validator_cls(self.doc)
        records = [fx.record_a_none(), fx.record_a_in_place(),
                   fx.record_b_stored(), fx.record_b_in_place()]
        stored = fx.record_b_stored()
        stored["partial_records"] = [fx.partial_stored()]
        records.append(stored)
        in_place = fx.record_b_in_place()
        in_place["partial_records"] = [fx.partial_in_place()]
        records.append(in_place)
        errors = list(validator.iter_errors(fx.index_v2(records)))
        self.assertEqual(errors, [])


# ------------------------------------------------------------- R017-04 --

class ReadPathBindingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def test_fifo_is_refused_without_blocking(self):
        fifo = self.dir / "pipe"
        os.mkfifo(fifo)
        outcome = {}

        def run():
            outcome["result"] = read_consistent(fifo)

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        worker.join(timeout=10)
        self.assertFalse(worker.is_alive(),
                         "read_consistent blocked on a FIFO")
        self.assertEqual(outcome["result"].status, "UNAVAILABLE")

    def test_expected_identity_accepts_the_validated_file(self):
        path = self.dir / "body.txt"
        path.write_bytes(b"validated body")
        st = os.stat(path)
        result = read_consistent(
            path, expected_identity=(st.st_dev, st.st_ino))
        self.assertEqual(result.status, "OK")
        self.assertEqual(result.data, b"validated body")

    def test_expected_identity_catches_pre_open_swap(self):
        # Validation approved file A; before the open, the path is
        # swapped to file B. The read must NOT consume B as if it
        # were the validated A (R017-04 test 3, Phase 1 portion).
        target_a = self.dir / "a.txt"
        target_a.write_bytes(b"approved body")
        target_b = self.dir / "b.txt"
        target_b.write_bytes(b"swapped-in body")
        link = self.dir / "link.txt"
        os.symlink(target_a, link)
        st = os.stat(link)
        identity_a = (st.st_dev, st.st_ino)
        link.unlink()
        os.symlink(target_b, link)
        result = read_consistent(link, expected_identity=identity_a)
        self.assertEqual(result.status, "STALE")
        self.assertIsNone(result.data)

    def test_mid_read_replacement_never_returns_old_body(self):
        # R017-04 test 6 (Phase 1 portion): the file is replaced
        # via os.replace during the read; the result is either the
        # new body read consistently on retry, or STALE -- never
        # the old body presented as current.
        path = self.dir / "body.txt"
        path.write_bytes(b"old body")
        staging = self.dir / "staging.txt"
        staging.write_bytes(b"new body, replaced atomically")
        calls = {"n": 0}

        def replace_once():
            calls["n"] += 1
            if calls["n"] == 1:
                os.replace(staging, path)

        result = read_consistent(path,
                                 between_reads_hook=replace_once)
        self.assertIn(result.status, ("OK", "STALE"))
        if result.status == "OK":
            self.assertEqual(result.data,
                             b"new body, replaced atomically")


if __name__ == "__main__":
    unittest.main()
