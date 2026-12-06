"""D3 tests: monotonic ULID issuance, uniqueness, tombstones."""
import tempfile
import threading
import unittest
from pathlib import Path

import fixtures as fx  # noqa: F401  (installs sys.path)
from schema_v2 import is_valid_ulid
from ulid_issuance import MonotonicULIDIssuer, ULIDRegistry, encode_ulid


class ULIDFormatTest(unittest.TestCase):
    def test_format(self):
        ulid = encode_ulid(1765000000000, 12345)
        self.assertEqual(len(ulid), 26)
        self.assertTrue(is_valid_ulid(ulid))

    def test_invalid_shapes(self):
        for bad in ("", "01ARZ3NDEKTSV4RRFFQ69G5FA",      # 25 chars
                    "01ARZ3NDEKTSV4RRFFQ69G5FAVV",          # 27 chars
                    "81ARZ3NDEKTSV4RRFFQ69G5FAV",           # overflow bit
                    "01ARZ3NDEKTSV4RRFFQ69G5FIL",           # I/L excluded
                    None, 42):
            self.assertFalse(is_valid_ulid(bad), bad)


class MonotonicIssuanceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.registry = ULIDRegistry(Path(self.tmp.name))

    def test_strictly_increasing_same_millisecond(self):
        fixed = 1765000000000
        issuer = MonotonicULIDIssuer(self.registry, clock_ms=lambda: fixed)
        issued = [issuer.issue() for _ in range(2000)]
        self.assertEqual(len(set(issued)), 2000)
        self.assertEqual(issued, sorted(issued))
        for earlier, later in zip(issued, issued[1:]):
            self.assertLess(earlier, later)

    def test_increasing_across_milliseconds(self):
        ticks = iter(range(1765000000000, 1765000001000))
        issuer = MonotonicULIDIssuer(self.registry,
                                     clock_ms=lambda: next(ticks))
        issued = [issuer.issue() for _ in range(500)]
        self.assertEqual(issued, sorted(issued))
        self.assertEqual(len(set(issued)), 500)

    def test_backwards_clock_still_monotonic(self):
        ticks = iter([2000, 1000, 1000, 500])
        issuer = MonotonicULIDIssuer(
            self.registry, clock_ms=lambda: next(ticks, 500))
        issued = [issuer.issue() for _ in range(4)]
        self.assertEqual(issued, sorted(issued))
        self.assertEqual(len(set(issued)), 4)

    def test_collision_rejected_and_tombstone_never_reused(self):
        issuer = MonotonicULIDIssuer(self.registry)
        first = issuer.issue()
        # Direct duplicate registration is a collision -> rejected.
        self.assertFalse(self.registry.register(first))
        # After deletion the ID is tombstoned: registration still
        # rejected, and the issuer never hands it out again.
        self.assertTrue(self.registry.mark_deleted(first))
        self.assertTrue(self.registry.contains(first))
        self.assertFalse(self.registry.register(first))
        more = [issuer.issue() for _ in range(100)]
        self.assertNotIn(first, more)

    def test_registry_persists_across_instances(self):
        issuer = MonotonicULIDIssuer(self.registry)
        kept = issuer.issue()
        other = ULIDRegistry(Path(self.tmp.name))
        self.assertTrue(other.contains(kept))
        self.assertFalse(other.register(kept))

    def test_concurrent_issuers_never_duplicate(self):
        results = []

        def worker():
            issuer = MonotonicULIDIssuer(
                ULIDRegistry(Path(self.tmp.name)))
            results.extend(issuer.issue() for _ in range(50))

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(results), 200)
        self.assertEqual(len(set(results)), 200)


if __name__ == "__main__":
    unittest.main()
