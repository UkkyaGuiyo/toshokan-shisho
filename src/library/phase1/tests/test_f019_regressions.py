"""F019-05 regression tests for the design-review audit fixes.

Each class maps to one of the external reviewer's required additions:
  * malformed-JSON fuzz sweep -- the validator never raises (F019-01)
  * unknown-field rejection at every level (F019-02)
  * parent_revision / classification / partial / time semantics
    (F019-03)
  * parallel first-initialization, state loss and corruption Fail
    Closed, concurrent issuance, crash/restart persistence (F019-04)
  * the D5 caller-side applicability check (audit section 5 note 1)
"""
import hashlib
import json
import tempfile
import threading
import unittest
from pathlib import Path

import fixtures as fx
from read_consistency import check_partial_applicability
from revision_issuance import (StateCorruptedError as RevCorrupted,
                               StateLostError as RevLost,
                               StoredRevisionIssuer)
from schema_v2 import (validate_classification, validate_index,
                       validate_parent_revision, validate_record_v2,
                       validate_source_range)
from ulid_issuance import (MonotonicULIDIssuer, StateCorruptedError,
                           StateLostError, ULIDRegistry)


# ------------------------------------------------------------- F019-01 --

TYPE_POOL = [None, True, False, 0, -1, 1.5, "", "x", [], [None],
             ["a", 1], {}, {"a": 1}, {"a": [1, {"b": None}]},
             [[]], {"x": {"y": {"z": []}}}]


def _mutations():
    """Yield (label, index) pairs: a valid index with one position
    replaced by each pool value, across every structural level."""
    base_records = [fx.record_b_stored(), fx.record_b_in_place(),
                    fx.record_a_none()]
    stored = fx.record_b_stored()
    stored["partial_records"] = [fx.partial_stored()]
    base_records.append(stored)

    def fresh():
        return fx.clone(base_records)

    for value in TYPE_POOL:
        recs = fresh()
        yield ("envelope.snapshot_at=%r" % (value,),
               {"schema_version": "4.0-g1", "snapshot_at": value,
                "records": recs})
        recs = fresh()
        yield ("envelope.records=%r" % (value,),
               {"schema_version": "4.0-g1", "records": value})
        for i in range(len(recs)):
            for field in ("record_id", "source", "search", "state",
                          "canonicality", "source_kind", "body",
                          "classification", "partial_records"):
                recs = fresh()
                recs[i][field] = value
                yield ("record[%d].%s=%r" % (i, field, value),
                       fx.index_v2(recs))
            for field in ("system", "locator", "path"):
                recs = fresh()
                if isinstance(recs[i].get("source"), dict):
                    recs[i]["source"][field] = value
                yield ("record[%d].source.%s=%r" % (i, field, value),
                       fx.index_v2(recs))
            for field in ("mode", "revision", "sha256_at_storage",
                          "locator", "source_locator"):
                recs = fresh()
                if isinstance(recs[i].get("body"), dict):
                    recs[i]["body"][field] = value
                yield ("record[%d].body.%s=%r" % (i, field, value),
                       fx.index_v2(recs))
            for axis in ("domain", "owner"):
                for field in ("axis_id", "node_id", "parent_node_id",
                              "taxonomy_version",
                              "classification_status", "rule_id",
                              "provenance"):
                    recs = fresh()
                    recs[i]["classification"]["axes"][axis][field] = value
                    yield ("record[%d].axis.%s.%s=%r"
                           % (i, axis, field, value), fx.index_v2(recs))
    # Partial-record positions.
    for value in TYPE_POOL:
        for field in ("partial_record_id", "kind", "parent_record_id",
                      "parent_revision", "source_range",
                      "taxonomy_version", "provenance"):
            recs = fresh()
            recs[3]["partial_records"][0][field] = value
            yield ("partial.%s=%r" % (field, value), fx.index_v2(recs))
        recs = fresh()
        recs[3]["partial_records"] = value
        yield ("partial_records=%r" % (value,), fx.index_v2(recs))
        recs = fresh()
        recs[3]["partial_records"][0] = value
        yield ("partial[0]=%r" % (value,), fx.index_v2(recs))


class ValidatorNeverRaisesTest(unittest.TestCase):
    def test_fuzz_sweep_returns_problems_never_exceptions(self):
        count = 0
        for label, index in _mutations():
            count += 1
            with self.subTest(mutation=label):
                kind, problems = validate_index(index)
                self.assertIn(kind, ("v2", "legacy", "unknown"))
                self.assertIsInstance(problems, list)
                for problem in problems:
                    self.assertIsInstance(problem, str)
        self.assertGreater(count, 1000)

    def test_non_object_index_shapes(self):
        for bad in (None, 42, "index", [], [1, 2], True):
            kind, problems = validate_index(bad)
            self.assertEqual(kind, "unknown")
            self.assertTrue(problems)

    def test_her_f019_01_repro_inputs(self):
        # record_id missing -> TypeError before the fix.
        record = fx.record_b_stored()
        del record["record_id"]
        self.assertTrue(validate_record_v2(record))
        # partial_records as an integer -> TypeError before the fix.
        record = fx.record_b_stored()
        record["partial_records"] = 42
        self.assertTrue(validate_record_v2(record))
        # body as a string with partial records -> AttributeError.
        record = fx.record_b_stored()
        record["body"] = "a string"
        record["partial_records"] = [fx.partial_stored()]
        self.assertTrue(validate_record_v2(record))
        # partial_record_id as an array -> TypeError.
        record = fx.record_b_stored()
        partial = fx.partial_stored()
        partial["partial_record_id"] = ["array"]
        record["partial_records"] = [partial]
        self.assertTrue(validate_record_v2(record))
        # parent_revision with mixed-type keys -> TypeError in the
        # error-formatting path (sorted()).
        self.assertTrue(validate_parent_revision(
            {1: "x", "form": "stored", "revision": 1}))
        self.assertTrue(validate_parent_revision(
            {("t",): 1, "form": "in_place", "sha256": fx.FAKE_SHA,
             "checked_at": fx.TZ_TIME}))
        # Unhashable record_id must not reach a set.
        record = fx.record_b_stored()
        record["record_id"] = ["unhashable"]
        self.assertTrue(validate_record_v2(record))
        kind, problems = validate_index(fx.index_v2([record, record]))
        self.assertTrue(problems)


# ------------------------------------------------------------- F019-02 --

class UnknownFieldRejectionTest(unittest.TestCase):
    def assertRejected(self, index):
        kind, problems = validate_index(index)
        self.assertTrue(
            any("unknown field" in p for p in problems), problems)

    def test_envelope_unknown_field(self):
        index = fx.index_v2([fx.record_b_stored()])
        index["unreviewed_payload"] = "text"
        self.assertRejected(index)

    def test_record_unknown_field_her_example(self):
        record = fx.record_a_none()
        record["unreviewed_payload"] = "full private text"
        self.assertRejected(fx.index_v2([record]))

    def test_source_and_search_unknown_fields(self):
        record = fx.record_b_stored()
        record["source"]["smuggled"] = "x"
        self.assertRejected(fx.index_v2([record]))
        record = fx.record_b_stored()
        record["search"]["smuggled"] = "x"
        self.assertRejected(fx.index_v2([record]))

    def test_body_unknown_field_per_mode(self):
        for make in (fx.record_a_none, fx.record_b_stored,
                     fx.record_a_in_place, fx.record_b_in_place):
            record = make()
            record["body"]["smuggled_text"] = "full private text"
            self.assertRejected(fx.index_v2([record]))

    def test_body_field_from_wrong_mode_rejected(self):
        record = fx.record_a_none()
        record["body"]["store_locator"] = "store://elsewhere"
        self.assertRejected(fx.index_v2([record]))
        record = fx.record_b_stored()
        record["body"]["source_locator"] = "https://example.invalid/"
        self.assertRejected(fx.index_v2([record]))

    def test_classification_and_axis_unknown_fields(self):
        record = fx.record_b_stored()
        record["classification"]["smuggled"] = 1
        self.assertRejected(fx.index_v2([record]))
        record = fx.record_b_stored()
        record["classification"]["axes"]["domain"]["smuggled"] = 1
        self.assertRejected(fx.index_v2([record]))

    def test_partial_record_unknown_field(self):
        record = fx.record_b_stored()
        partial = fx.partial_stored()
        partial["smuggled"] = "x"
        record["partial_records"] = [partial]
        self.assertRejected(fx.index_v2([record]))

    def test_source_range_unknown_field_per_type(self):
        ranges = [
            {"type": "byte_range", "start": 0, "end": 5},
            {"type": "line_range", "start_line": 1, "end_line": 2},
            {"type": "heading_anchor", "heading_path": ["A"],
             "occurrence": 1},
            {"type": "time_range", "start": fx.TZ_TIME,
             "end": "2030-01-04T12:00:00+09:00"},
            {"type": "message_range", "message_ids": ["m1"]},
        ]
        for value in ranges:
            bad = dict(value, smuggled="x")
            problems = validate_source_range(bad)
            self.assertTrue(
                any("unknown field" in p for p in problems),
                (value, problems))


# ------------------------------------------------------------- F019-03 --

class SemanticValidationTest(unittest.TestCase):
    def test_parent_revision_must_equal_parent_revision(self):
        parent = fx.record_b_stored()
        partial = fx.partial_stored()
        partial["parent_revision"] = {"form": "stored", "revision": 999}
        parent["partial_records"] = [partial]
        self.assertTrue(validate_record_v2(parent))
        parent = fx.record_b_stored()
        parent["partial_records"] = [fx.partial_stored()]
        self.assertEqual(validate_record_v2(parent), [])

    def test_unclassified_axis_parent_node_must_be_null(self):
        record = fx.record_b_stored()
        record["classification"]["axes"]["owner"]["parent_node_id"] = \
            "some-node"
        self.assertTrue(validate_record_v2(record))

    def test_partial_field_types_enforced(self):
        for field, bad in (("kind", 42), ("taxonomy_version", None),
                           ("provenance", 42), ("kind", ""),
                           ("taxonomy_version", "")):
            parent = fx.record_b_stored()
            partial = fx.partial_stored()
            partial[field] = bad
            parent["partial_records"] = [partial]
            self.assertTrue(validate_record_v2(parent), (field, bad))

    def test_classification_provenance_type_enforced(self):
        record = fx.record_b_stored()
        record["classification"]["axes"]["domain"]["provenance"] = 42
        self.assertTrue(validate_record_v2(record))

    def test_time_range_compared_as_instants_across_timezones(self):
        # String order says start < end; instant order says the
        # opposite (start 01:00 UTC, end 00:00 UTC). Her repro.
        bad = {"type": "time_range",
               "start": "2030-01-04T01:00:00+00:00",
               "end": "2030-01-04T09:00:00+09:00"}
        self.assertTrue(validate_source_range(bad))
        good = {"type": "time_range",
                "start": "2030-01-04T09:00:00+09:00",
                "end": "2030-01-04T01:00:00+00:00"}
        self.assertEqual(validate_source_range(good), [])

    def test_message_range_is_a_strict_union(self):
        both = {"type": "message_range", "message_ids": ["m1"],
                "turn_start": 0, "turn_end": 2}
        self.assertTrue(validate_source_range(both))
        half = {"type": "message_range", "turn_start": 0}
        self.assertTrue(validate_source_range(half))
        neither = {"type": "message_range"}
        self.assertTrue(validate_source_range(neither))
        self.assertEqual(validate_source_range(
            {"type": "message_range", "message_ids": ["m1"]}), [])
        self.assertEqual(validate_source_range(
            {"type": "message_range", "turn_start": 0,
             "turn_end": 0}), [])


# ------------------------------------------------------------- F019-04 --

class ParallelFirstInitTest(unittest.TestCase):
    def _run_parallel_init(self, ctor, rounds):
        for _ in range(rounds):
            with tempfile.TemporaryDirectory() as tmp:
                barrier = threading.Barrier(8)
                errors = []

                def construct():
                    try:
                        barrier.wait()
                        ctor(Path(tmp))
                    except Exception as exc:  # noqa: BLE001
                        errors.append(exc)

                threads = [threading.Thread(target=construct)
                           for _ in range(8)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
                self.assertEqual(errors, [])

    def test_ulid_registry_parallel_first_init(self):
        # Her repro: 30 rounds x 8 parallel -> 195 exceptions.
        self._run_parallel_init(ULIDRegistry, rounds=30)

    def test_revision_issuer_parallel_first_init(self):
        # Her repro: 20 rounds x 8 parallel -> 137 exceptions.
        self._run_parallel_init(StoredRevisionIssuer, rounds=20)


class StateLossAndCorruptionTest(unittest.TestCase):
    def test_ulid_state_loss_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            registry = ULIDRegistry(d)
            issued = MonotonicULIDIssuer(registry).issue()
            (d / "ulid_registry.json").unlink()
            with self.assertRaises(StateLostError):
                ULIDRegistry(d)
            with self.assertRaises(StateLostError):
                registry.register(issued)

    def test_revision_state_loss_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            issuer = StoredRevisionIssuer(d)
            self.assertEqual(issuer.issue("record-X"), 1)
            (d / "revision_state.json").unlink()
            with self.assertRaises(RevLost):
                StoredRevisionIssuer(d)
            with self.assertRaises(RevLost):
                issuer.issue("record-X")

    def test_ulid_state_corruption_fails_closed(self):
        variants = [
            b"this is not json",
            b"[1, 2, 3]",
            b'{"format": "other/9", "issued": [], "tombstones": []}',
            b'{"format": "ulid-registry/1", "issued": ["not-a-ulid"],'
            b' "tombstones": []}',
            b'{"format": "ulid-registry/1", "issued": []}',
        ]
        for blob in variants:
            with tempfile.TemporaryDirectory() as tmp:
                d = Path(tmp)
                ULIDRegistry(d)
                (d / "ulid_registry.json").write_bytes(blob)
                with self.assertRaises(StateCorruptedError, msg=blob):
                    ULIDRegistry(d)

    def test_revision_state_corruption_fails_closed(self):
        variants = [
            b"not json at all",
            b'"just a string"',
            b'{"format": "revision-state/1", "records":'
            b' {"r": {"last_issued": "one", "deleted": false}}}',
            b'{"format": "revision-state/1", "records":'
            b' {"r": {"last_issued": 1}}}',
            b'{"records": {}}',
        ]
        for blob in variants:
            with tempfile.TemporaryDirectory() as tmp:
                d = Path(tmp)
                StoredRevisionIssuer(d)
                (d / "revision_state.json").write_bytes(blob)
                with self.assertRaises(RevCorrupted, msg=blob):
                    StoredRevisionIssuer(d)


class ConcurrentIssuanceTest(unittest.TestCase):
    def test_single_issuer_concurrent_issue_is_monotonic(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = ULIDRegistry(Path(tmp))
            fixed = 1765000000000
            issuer = MonotonicULIDIssuer(
                registry, clock_ms=lambda: fixed)
            per_thread = [[] for _ in range(8)]

            def worker(slot):
                for _ in range(250):
                    per_thread[slot].append(issuer.issue())

            threads = [threading.Thread(target=worker, args=(i,))
                       for i in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            all_values = [v for seq in per_thread for v in seq]
            self.assertEqual(len(all_values), 2000)
            self.assertEqual(len(set(all_values)), 2000)
            for seq in per_thread:
                self.assertEqual(seq, sorted(seq))
                for earlier, later in zip(seq, seq[1:]):
                    self.assertLess(earlier, later)


class PersistenceAndRestoreTest(unittest.TestCase):
    def test_ulid_issuance_survives_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            issuer = MonotonicULIDIssuer(ULIDRegistry(d))
            kept = [issuer.issue() for _ in range(5)]
            ULIDRegistry(d).mark_deleted(kept[0])
            # Simulated restart: fresh objects, same directory.
            registry2 = ULIDRegistry(d)
            for value in kept:
                self.assertFalse(registry2.register(value))
            more = MonotonicULIDIssuer(registry2).issue()
            self.assertNotIn(more, kept)

    def test_revision_issuance_survives_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            issuer = StoredRevisionIssuer(d)
            self.assertEqual([issuer.issue("rec") for _ in range(3)],
                             [1, 2, 3])
            issuer2 = StoredRevisionIssuer(d)
            self.assertEqual(issuer2.last_issued("rec"), 3)
            self.assertEqual(issuer2.issue("rec"), 4)

    def test_ulid_backup_and_restore_after_loss(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "live"
            backup = Path(tmp) / "backup"
            registry = ULIDRegistry(d)
            kept = MonotonicULIDIssuer(registry).issue()
            registry.create_backup(backup)
            (d / "ulid_registry.json").unlink()
            with self.assertRaises(StateLostError):
                ULIDRegistry(d)
            restored = ULIDRegistry.restore(d, backup)
            self.assertFalse(restored.register(kept))
            self.assertTrue(restored.contains(kept))

    def test_revision_backup_and_restore_after_loss(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "live"
            backup = Path(tmp) / "backup"
            issuer = StoredRevisionIssuer(d)
            self.assertEqual(issuer.issue("rec"), 1)
            self.assertEqual(issuer.issue("rec"), 2)
            issuer.create_backup(backup)
            (d / "revision_state.json").unlink()
            with self.assertRaises(RevLost):
                StoredRevisionIssuer(d)
            restored = StoredRevisionIssuer.restore(d, backup)
            self.assertEqual(restored.issue("rec"), 3)

    def test_restore_rejects_invalid_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "live"
            backup = Path(tmp) / "backup"
            backup.mkdir()
            (backup / "ulid_registry.json").write_text(
                json.dumps({"format": "ulid-registry/1",
                            "issued": ["bogus"], "tombstones": []}))
            with self.assertRaises(StateCorruptedError):
                ULIDRegistry.restore(d, backup)


# ------------------------------------------------------- D5 connection --

class PartialApplicabilityTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def test_matching_hash_applies(self):
        payload = b"parent body v1"
        path = self.dir / "body.txt"
        path.write_bytes(payload)
        result = check_partial_applicability(
            path, hashlib.sha256(payload).hexdigest())
        self.assertEqual(result.status, "OK")
        self.assertEqual(result.data, payload)

    def test_changed_body_is_stale_and_carries_no_data(self):
        path = self.dir / "body.txt"
        path.write_bytes(b"parent body v2 -- changed")
        pinned = hashlib.sha256(b"parent body v1").hexdigest()
        result = check_partial_applicability(path, pinned)
        self.assertEqual(result.status, "STALE")
        self.assertIsNone(result.data)
        self.assertIsNone(result.parsed)

    def test_missing_file_is_unavailable(self):
        result = check_partial_applicability(
            self.dir / "nope.txt", "0" * 64)
        self.assertEqual(result.status, "UNAVAILABLE")


if __name__ == "__main__":
    unittest.main()
