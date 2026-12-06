"""D4 tests: stored revision integer issuance."""
import tempfile
import threading
import unittest
from pathlib import Path

import fixtures as fx  # noqa: F401
from revision_issuance import DeletedRecordError, StoredRevisionIssuer


class RevisionIssuanceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.issuer = StoredRevisionIssuer(Path(self.tmp.name))

    def test_starts_at_one_and_increments(self):
        self.assertEqual(self.issuer.issue("rec-a"), 1)
        self.assertEqual(self.issuer.issue("rec-a"), 2)
        self.assertEqual(self.issuer.issue("rec-a"), 3)

    def test_per_record_independence(self):
        self.assertEqual(self.issuer.issue("rec-a"), 1)
        self.assertEqual(self.issuer.issue("rec-b"), 1)
        self.assertEqual(self.issuer.issue("rec-a"), 2)
        self.assertEqual(self.issuer.issue("rec-b"), 2)

    def test_persistence_across_instances(self):
        self.assertEqual(self.issuer.issue("rec-a"), 1)
        other = StoredRevisionIssuer(Path(self.tmp.name))
        self.assertEqual(other.issue("rec-a"), 2)
        self.assertEqual(other.last_issued("rec-a"), 2)

    def test_deleted_record_revisions_never_reused(self):
        # F020-04 contract change (design-review, her
        # recommendation adopted): deletion is TERMINAL. The
        # pre-F020 version of this test expected issue() after
        # deletion to return 3; under the adopted contract issue()
        # refuses, which is exactly what guarantees the deleted
        # record's revisions are never reused. This is the single
        # existing test whose expectation the F020-04 contract
        # change revises; all other Phase 1 tests are unchanged.
        self.assertEqual(self.issuer.issue("rec-a"), 1)
        self.assertEqual(self.issuer.issue("rec-a"), 2)
        self.issuer.mark_deleted("rec-a")
        self.assertTrue(self.issuer.is_deleted("rec-a"))
        with self.assertRaises(DeletedRecordError):
            self.issuer.issue("rec-a")
        # The counter is preserved as a tombstone and never moves.
        self.assertEqual(self.issuer.last_issued("rec-a"), 2)

    def test_gap_from_failure_is_kept(self):
        # Issuance consumes the value immediately; a caller that
        # fails afterwards leaves a gap instead of rolling back.
        self.assertEqual(self.issuer.issue("rec-a"), 1)
        _consumed_then_failed = self.issuer.issue("rec-a")
        self.assertEqual(self.issuer.issue("rec-a"), 3)
        self.assertEqual(self.issuer.last_issued("rec-a"), 3)

    def test_concurrent_issuance_is_exclusive(self):
        results = []

        def worker():
            issuer = StoredRevisionIssuer(Path(self.tmp.name))
            results.extend(issuer.issue("shared") for _ in range(25))

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(results), list(range(1, 101)))


if __name__ == "__main__":
    unittest.main()
