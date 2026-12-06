"""Phase 1 acceptance tests: valid 2.0-g1 structures pass."""
import unittest

import fixtures as fx
from schema_v2 import (classify_schema, validate_index,
                       validate_parent_revision, validate_record_v2,
                       validate_source_range)


class ValidRecordsTest(unittest.TestCase):
    def test_all_allowed_combinations_pass(self):
        records = [fx.record_a_none(), fx.record_a_in_place(),
                   fx.record_b_stored(), fx.record_b_in_place()]
        for record in records:
            self.assertEqual(validate_record_v2(record), [],
                             record["record_id"])
        kind, problems = validate_index(fx.index_v2(records))
        self.assertEqual(kind, "v2")
        self.assertEqual(problems, [])

    def test_partial_classification_is_allowed(self):
        # The 'owner' axis in the fixture is UNCLASSIFIED while
        # 'domain' is CLASSIFIED: a partial ladder position.
        record = fx.record_b_stored()
        self.assertEqual(validate_record_v2(record), [])

    def test_partial_records_both_forms_pass(self):
        stored = fx.record_b_stored()
        stored["partial_records"] = [fx.partial_stored()]
        in_place = fx.record_b_in_place()
        in_place["partial_records"] = [fx.partial_in_place()]
        self.assertEqual(validate_record_v2(stored), [])
        self.assertEqual(validate_record_v2(in_place), [])

    def test_parent_revision_final_forms_pass(self):
        self.assertEqual(validate_parent_revision(
            {"form": "stored", "revision": 3}), [])
        self.assertEqual(validate_parent_revision(
            {"form": "in_place", "sha256": fx.FAKE_SHA,
             "checked_at": fx.TZ_TIME}), [])

    def test_all_source_range_types_pass(self):
        good = [
            {"type": "byte_range", "start": 0, "end": 5},
            {"type": "line_range", "start_line": 1, "end_line": 1},
            {"type": "heading_anchor", "heading_path": ["A", "B"],
             "occurrence": 2},
            {"type": "time_range", "start": fx.TZ_TIME,
             "end": "2030-01-04T12:00:00+09:00"},
            {"type": "message_range", "message_ids": ["m1", "m2"]},
            {"type": "message_range", "turn_start": 0, "turn_end": 4},
        ]
        for value in good:
            self.assertEqual(validate_source_range(value), [], value)

    def test_classify_schema_reports_v2(self):
        kind, problems = classify_schema(
            fx.index_v2([fx.record_b_stored()]))
        self.assertEqual((kind, problems), ("v2", []))


if __name__ == "__main__":
    unittest.main()
