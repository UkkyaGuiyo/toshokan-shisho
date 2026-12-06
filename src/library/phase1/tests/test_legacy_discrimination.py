"""Legacy-schema discrimination (section 8 item 8).

A 1.0-g1 index is identified AS LEGACY: it is not accepted as
2.0-g1, and validation never mutates it (no implicit conversion
on read, D1 conditions 3-4).
"""
import copy
import json
import unittest
from pathlib import Path

import fixtures as fx
from schema_v2 import classify_schema, validate_index

PACKAGE_ROOT = Path(__file__).resolve().parents[4]
SAMPLE_LEGACY_INDEX = (PACKAGE_ROOT / "samples"
                       / "sample_index_g1.json")


class LegacyDiscriminationTest(unittest.TestCase):
    def test_synthetic_legacy_index_identified(self):
        kind, problems = classify_schema(fx.legacy_index())
        self.assertEqual(kind, "legacy")
        self.assertEqual(problems, [])

    def test_legacy_is_not_v2(self):
        kind, _ = validate_index(fx.legacy_index())
        self.assertNotEqual(kind, "v2")

    def test_validation_does_not_mutate_legacy(self):
        index = fx.legacy_index()
        before = copy.deepcopy(index)
        classify_schema(index)
        self.assertEqual(index, before)

    def test_sample_legacy_index_identified_as_legacy(self):
        # A real 1.0-g1 index file (here: the bundled synthetic
        # sample) must be identified as the old schema, never
        # silently treated as the new one. Read-only identification;
        # nothing is ingested or converted.
        data = json.loads(
            SAMPLE_LEGACY_INDEX.read_text(encoding="utf-8"))
        self.assertGreater(len(data["records"]), 0)
        before = copy.deepcopy(data)
        kind, problems = classify_schema(data)
        self.assertEqual(kind, "legacy")
        self.assertEqual(problems, [])
        self.assertEqual(data, before)


if __name__ == "__main__":
    unittest.main()
