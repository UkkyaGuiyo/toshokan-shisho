"""Phase 1 rejection tests: every invalid shape is Fail Closed.

Covers section 8 items 8-9 of design-review: forbidden
canonicality x body.mode combinations, unknown schema_version,
malformed parent_revision, mixed-form fields, and the hash-holding
rules of F012-01.
"""
import unittest

import fixtures as fx
from schema_v2 import (classify_schema, validate_index,
                       validate_parent_revision, validate_record_v2)


def problems_of(record):
    return validate_record_v2(record)


class CombinationRejectionTest(unittest.TestCase):
    def test_a_stored_is_forbidden(self):
        record = fx.record_b_stored()
        record["canonicality"] = "A"
        self.assertTrue(problems_of(record))

    def test_b_none_is_forbidden(self):
        record = fx.record_a_none()
        record["canonicality"] = "B"
        self.assertTrue(problems_of(record))

    def test_unknown_canonicality_rejected(self):
        record = fx.record_b_stored()
        record["canonicality"] = "C"
        self.assertTrue(problems_of(record))

    def test_missing_canonicality_rejected(self):
        record = fx.record_b_stored()
        del record["canonicality"]
        self.assertTrue(problems_of(record))


class BodyFieldRejectionTest(unittest.TestCase):
    def test_stored_missing_revision(self):
        record = fx.record_b_stored()
        del record["body"]["revision"]
        self.assertTrue(problems_of(record))

    def test_stored_revision_not_positive_int(self):
        for bad in (0, -1, 1.5, "1", True, None):
            record = fx.record_b_stored()
            record["body"]["revision"] = bad
            self.assertTrue(problems_of(record), bad)

    def test_stored_bad_sha(self):
        record = fx.record_b_stored()
        record["body"]["sha256_at_storage"] = "abc"
        self.assertTrue(problems_of(record))

    def test_b_in_place_requires_last_checked(self):
        record = fx.record_b_in_place()
        del record["body"]["sha256_last_checked"]
        self.assertTrue(problems_of(record))
        record = fx.record_b_in_place()
        del record["body"]["sha256_last_checked_at"]
        self.assertTrue(problems_of(record))

    def test_a_in_place_must_not_hold_last_checked(self):
        # F012-01: A-type in_place holds no last-checked hash.
        record = fx.record_a_in_place()
        record["body"]["sha256_last_checked"] = fx.FAKE_SHA
        record["body"]["sha256_last_checked_at"] = fx.TZ_TIME
        self.assertTrue(problems_of(record))

    def test_naive_datetime_rejected(self):
        record = fx.record_b_stored()
        record["body"]["stored_at"] = "2030-01-04T11:00:00"
        self.assertTrue(problems_of(record))


class ParentRevisionRejectionTest(unittest.TestCase):
    def test_missing_form(self):
        self.assertTrue(validate_parent_revision({"revision": 1}))
        self.assertTrue(validate_parent_revision(
            {"sha256": fx.FAKE_SHA, "checked_at": fx.TZ_TIME}))

    def test_mixed_forms(self):
        self.assertTrue(validate_parent_revision(
            {"form": "stored", "revision": 1, "sha256": fx.FAKE_SHA,
             "checked_at": fx.TZ_TIME}))
        self.assertTrue(validate_parent_revision(
            {"form": "in_place", "sha256": fx.FAKE_SHA,
             "checked_at": fx.TZ_TIME, "revision": 1}))

    def test_stored_revision_values(self):
        for bad in (0, -2, 2.0, "3", True):
            self.assertTrue(validate_parent_revision(
                {"form": "stored", "revision": bad}), bad)

    def test_in_place_sha_and_time(self):
        self.assertTrue(validate_parent_revision(
            {"form": "in_place", "sha256": "zz" * 32,
             "checked_at": fx.TZ_TIME}))
        self.assertTrue(validate_parent_revision(
            {"form": "in_place", "sha256": fx.FAKE_SHA[:63],
             "checked_at": fx.TZ_TIME}))
        self.assertTrue(validate_parent_revision(
            {"form": "in_place", "sha256": fx.FAKE_SHA,
             "checked_at": "2030-01-04T11:00:00"}))  # no timezone

    def test_unknown_form_and_non_object(self):
        self.assertTrue(validate_parent_revision({"form": "other"}))
        self.assertTrue(validate_parent_revision("stored:1"))
        self.assertTrue(validate_parent_revision(None))

    def test_form_must_match_parent_mode(self):
        parent = fx.record_b_stored()
        partial = fx.partial_in_place(parent_id=parent["record_id"])
        parent["partial_records"] = [partial]
        self.assertTrue(problems_of(parent))

    def test_partial_on_none_parent_rejected(self):
        parent = fx.record_a_none()
        partial = fx.partial_stored(parent_id=parent["record_id"])
        partial["parent_revision"] = {"form": "stored", "revision": 1}
        parent["partial_records"] = [partial]
        self.assertTrue(problems_of(parent))

    def test_partial_bad_ulid_and_parent_link(self):
        parent = fx.record_b_stored()
        partial = fx.partial_stored(ulid="not-a-ulid")
        parent["partial_records"] = [partial]
        self.assertTrue(problems_of(parent))
        parent = fx.record_b_stored()
        partial = fx.partial_stored(parent_id="synthetic:other")
        parent["partial_records"] = [partial]
        self.assertTrue(problems_of(parent))

    def test_free_text_source_range_rejected(self):
        parent = fx.record_b_stored()
        partial = fx.partial_stored()
        partial["source_range"] = "lines 3 to 9"
        parent["partial_records"] = [partial]
        self.assertTrue(problems_of(parent))


class SchemaVersionRejectionTest(unittest.TestCase):
    def test_unknown_version_9_9_fail_closed(self):
        index = fx.index_v2([fx.record_b_stored()])
        index["schema_version"] = "9.9"
        kind, problems = classify_schema(index)
        self.assertEqual(kind, "unknown")
        self.assertTrue(problems)

    def test_missing_version_fail_closed(self):
        index = fx.index_v2([fx.record_b_stored()])
        del index["schema_version"]
        kind, problems = classify_schema(index)
        self.assertEqual(kind, "unknown")
        self.assertTrue(problems)

    def test_v2_label_on_legacy_shaped_records_rejected(self):
        # A 1.0-g1-shaped record relabelled 2.0-g1 must not pass:
        # no silent conversion, no implicit acceptance.
        index = {"schema_version": "2.0-g1",
                 "records": [fx.legacy_record()]}
        kind, problems = validate_index(index)
        self.assertEqual(kind, "v2")
        self.assertTrue(problems)

    def test_duplicate_partial_id_across_index_rejected(self):
        a = fx.record_b_stored("synthetic:dup-a")
        a["partial_records"] = [fx.partial_stored(
            parent_id="synthetic:dup-a")]
        b = fx.record_b_stored("synthetic:dup-b")
        b["partial_records"] = [fx.partial_stored(
            parent_id="synthetic:dup-b")]
        kind, problems = validate_index(fx.index_v2([a, b]))
        self.assertTrue(any("unique" in p for p in problems))


if __name__ == "__main__":
    unittest.main()
