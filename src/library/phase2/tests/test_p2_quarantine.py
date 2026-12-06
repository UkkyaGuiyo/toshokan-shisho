"""P2-QZ-01..04: quarantine registry persistence and the
librarian's all-paths gate (phase2_test_plan_r017.md
section 2.5; quarantine_registry_spec.md QZ-01/QZ-02/QZ-03,
Q022-04, Q023-01, Q024-02).
"""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from p2util import PHASE2, TS, TS2, TS3  # noqa: E402
from quarantine_registry import (  # noqa: E402
    FailClosedError, LibrarianAccess, NotAvailableError,
    QuarantineConflictError, QuarantineCorruptError,
    QuarantineRegistry, QuarantineValidationError)

ADD = dict(quarantined_at=TS, declaration_locator="decl/1",
           declaration_summary="no export of this record",
           discovered_by="clerk-posthoc")


def _catalog():
    return {
        "r1": {"title": "alpha record", "body": "BODY-1",
               "redacted_body": "REDACTED-1",
               "state": "ACTIVE"},
        "r2": {"title": "alpha other", "body": "BODY-2",
               "redacted_body": None, "state": "STALE"},
    }


class P2QZ01WriteFailureTest(unittest.TestCase):
    def test_write_failure_halts_all_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg = QuarantineRegistry(tmp)
            access = LibrarianAccess(reg, _catalog())
            self.assertEqual(access.search("alpha"),
                             ["r1", "r2"])
            # Inject a write failure: the registry file is
            # replaced by a directory, so both load and the
            # atomic replace fail. (chmod would not work:
            # the lab runs as root, which ignores mode bits.)
            regfile = Path(tmp) / "quarantine_registry.json"
            saved = regfile.read_bytes() \
                if regfile.exists() else None
            if regfile.exists():
                regfile.unlink()
            regfile.mkdir()
            ok = access.quarantine_discovered("r1", **ADD)
            regfile.rmdir()
            if saved is not None:
                regfile.write_bytes(saved)
            self.assertFalse(ok)
            self.assertTrue(access.halted)
            # ALL four paths stop; the target is not served
            # anywhere, and neither is anything else.
            for call in (lambda: access.search("alpha"),
                         lambda: access.candidates("alpha"),
                         lambda: access.fetch_body("r2"),
                         lambda: access.diagnostics()):
                with self.assertRaises(FailClosedError):
                    call()
            # Quarantine was NOT reported established: no
            # entry persisted.
            self.assertIsNone(reg.status_of("r1"))
            # Recovery: retry succeeds, halt clears, and only
            # then is r1 blocked (as QUARANTINED).
            self.assertTrue(
                access.quarantine_discovered("r1", **ADD))
            self.assertFalse(access.halted)
            self.assertEqual(access.search("alpha"), ["r2"])

    def test_corrupt_registry_stops_all_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg = QuarantineRegistry(tmp)
            access = LibrarianAccess(reg, _catalog())
            (Path(tmp) / "quarantine_registry.json").write_text(
                '{"entries": [{"record_id": 42}]}')
            for call in (lambda: access.search("alpha"),
                         lambda: access.fetch_body("r1"),
                         lambda: access.diagnostics()):
                with self.assertRaises(FailClosedError):
                    call()


class P2QZ02ReleaseOrderingTest(unittest.TestCase):
    def _access_with(self, tmp):
        reg = QuarantineRegistry(tmp)
        return reg, LibrarianAccess(reg, _catalog())

    def test_quarantined_blocked_everywhere_body_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg, access = self._access_with(tmp)
            self.assertTrue(
                access.quarantine_discovered("r1", **ADD))
            self.assertEqual(access.search("alpha"), ["r2"])
            self.assertEqual(
                [c["record_id"] for c in
                 access.candidates("alpha")], ["r2"])
            with self.assertRaises(NotAvailableError):
                access.fetch_body("r1")
            self.assertNotIn("r1",
                             access.diagnostics()["record_ids"])
            # The body itself is untouched by quarantine
            # (spec section 5).
            self.assertEqual(access.catalog["r1"]["body"],
                             "BODY-1")
            # Axis separation: catalog state is unchanged.
            self.assertEqual(access.catalog["r1"]["state"],
                             "ACTIVE")
            self.assertEqual(access.catalog["r2"]["state"],
                             "STALE")

    def test_delete_stays_processing_until_complete(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg, access = self._access_with(tmp)
            access.quarantine_discovered("r1", **ADD)
            reg.decide("r1", TS2, "user-dec/1", "delete")
            self.assertEqual(reg.status_of("r1"),
                             "PROCESSING")
            with self.assertRaises(NotAvailableError):
                access.fetch_body("r1")
            self.assertEqual(access.search("alpha"), ["r2"])
            reg.complete_processing("r1", TS3)
            self.assertEqual(reg.status_of("r1"), "RELEASED")
            # RELEASED after delete is history only: the
            # record never becomes fetchable again.
            with self.assertRaises(NotAvailableError):
                access.fetch_body("r1")

    def test_redact_stays_processing_until_complete(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg, access = self._access_with(tmp)
            access.quarantine_discovered("r1", **ADD)
            reg.decide("r1", TS2, "user-dec/1", "redact")
            self.assertEqual(reg.status_of("r1"),
                             "PROCESSING")
            # Neither the original nor the redacted body is
            # served before verification completes.
            with self.assertRaises(NotAvailableError):
                access.fetch_body("r1")
            reg.complete_processing("r1", TS3)
            self.assertEqual(access.fetch_body("r1"),
                             "REDACTED-1")

    def test_keep_releases_immediately(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg, access = self._access_with(tmp)
            access.quarantine_discovered("r1", **ADD)
            reg.decide("r1", TS2, "user-dec/1", "keep")
            self.assertEqual(reg.status_of("r1"), "RELEASED")
            self.assertEqual(access.fetch_body("r1"), "BODY-1")

    def test_no_release_without_decision_ref(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg, access = self._access_with(tmp)
            access.quarantine_discovered("r1", **ADD)
            with self.assertRaises(QuarantineValidationError):
                reg.decide("r1", TS2, "", "keep")
            with self.assertRaises(QuarantineValidationError):
                reg.decide("r1", TS2, None, "keep")
            self.assertEqual(reg.status_of("r1"),
                             "QUARANTINED")


class P2QZ03PersistenceTest(unittest.TestCase):
    def test_duplicate_add_idempotent_and_conflict(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg = QuarantineRegistry(tmp)
            reg.add("r1", **ADD)
            again = reg.add("r1", **ADD)
            self.assertEqual(again["status"], "QUARANTINED")
            self.assertEqual(len(reg._load()["entries"]), 1)
            other = dict(ADD, declaration_locator="decl/2")
            with self.assertRaises(QuarantineConflictError):
                reg.add("r1", **other)
            self.assertEqual(len(reg._load()["entries"]), 1)

    def test_restart_durability_and_corruption_detection(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg = QuarantineRegistry(tmp)
            reg.add("r1", **ADD)
            reg2 = QuarantineRegistry(tmp)  # restart
            self.assertEqual(reg2.status_of("r1"),
                             "QUARANTINED")
            # Corrupt entry shape -> strict startup failure.
            (Path(tmp) / "quarantine_registry.json").write_text(
                '{"entries": [{"record_id": "r1", '
                '"status": "QUARANTINED"}]}')
            with self.assertRaises(QuarantineCorruptError):
                QuarantineRegistry(tmp)

    def test_concurrent_adds_serialize(self):
        child = """
import sys
sys.path.insert(0, {p2!r})
from quarantine_registry import QuarantineRegistry
reg = QuarantineRegistry(sys.argv[1])
tag = sys.argv[2]
for i in range(5):
    reg.add("rec-%s-%d" % (tag, i),
            quarantined_at={ts!r},
            declaration_locator="decl/mp",
            declaration_summary="x", discovered_by=tag)
print("done")
""".format(p2=str(PHASE2), ts=TS)
        with tempfile.TemporaryDirectory() as tmp:
            QuarantineRegistry(tmp)
            procs = []
            for w in range(4):
                driver = ("import sys\nsys.argv = ['mp', %r, "
                          "'w%d']\n%s" % (tmp, w, child))
                procs.append(subprocess.Popen(
                    [sys.executable, "-c", driver],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, text=True))
            for p in procs:
                out, err = p.communicate(timeout=120)
                self.assertEqual(p.returncode, 0, err[-800:])
            reg = QuarantineRegistry(tmp)
            self.assertEqual(len(reg._load()["entries"]), 20)


class P2QZ04DispositionMatrixTest(unittest.TestCase):
    """All handling x disposition combinations (Q023-01 as
    extended by Q024-02). A synthetic 'original version' file
    stands in for the frozen stored version; its deletion is
    performed by the test ONLY at the point spec 5.6 allows.
    """

    def _setup(self, tmp):
        reg = QuarantineRegistry(tmp)
        reg.add("r1", **ADD)
        original = Path(tmp) / "original_version.bin"
        original.write_bytes(b"ORIGINAL VERSION BYTES")
        return reg, original

    def test_1_redact_unspecified_disposition_records_keep(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg, original = self._setup(tmp)
            entry = reg.decide("r1", TS2, "user-dec/1",
                               "redact")
            self.assertEqual(
                entry["release"]
                ["original_version_disposition"], "KEEP")
            self.assertIsNone(
                entry["release"]
                ["original_disposition_decision_ref"])
            reg.complete_processing("r1", TS3)
            # KEEP: the original version remains.
            self.assertTrue(original.exists())

    def test_2_redact_delete_without_ref_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg, original = self._setup(tmp)
            with self.assertRaises(QuarantineValidationError):
                reg.decide("r1", TS2, "user-dec/1", "redact",
                           original_version_disposition="DELETE")
            self.assertEqual(reg.status_of("r1"),
                             "QUARANTINED")
            self.assertTrue(original.exists())

    def test_3_redact_delete_with_ref_ordering(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg, original = self._setup(tmp)
            reg.decide("r1", TS2, "user-dec/1", "redact",
                       original_version_disposition="DELETE",
                       original_disposition_decision_ref=
                       "user-dec/1-disp")
            # Before the redacted version is verified and
            # RELEASED: the original must NOT be deleted
            # (never leave only an unverified version).
            self.assertEqual(reg.status_of("r1"),
                             "PROCESSING")
            self.assertTrue(original.exists())
            reg.complete_processing("r1", TS3)
            self.assertEqual(reg.status_of("r1"), "RELEASED")
            # Only NOW may the caller delete the original.
            original.unlink()
            self.assertFalse(original.exists())

    def test_4_keep_requires_keep_disposition_and_null_ref(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg, original = self._setup(tmp)
            with self.assertRaises(QuarantineValidationError):
                reg.decide("r1", TS2, "user-dec/1", "keep",
                           original_version_disposition="DELETE",
                           original_disposition_decision_ref="x")
            with self.assertRaises(QuarantineValidationError):
                reg.decide("r1", TS2, "user-dec/1", "keep",
                           original_version_disposition="KEEP",
                           original_disposition_decision_ref="x")
            entry = reg.decide("r1", TS2, "user-dec/1", "keep",
                               original_version_disposition=
                               "KEEP")
            self.assertEqual(entry["status"], "RELEASED")
            self.assertTrue(original.exists())

    def test_5_delete_requires_keep_disposition_and_null_ref(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg, original = self._setup(tmp)
            with self.assertRaises(QuarantineValidationError):
                reg.decide("r1", TS2, "user-dec/1", "delete",
                           original_version_disposition="DELETE",
                           original_disposition_decision_ref="x")
            with self.assertRaises(QuarantineValidationError):
                reg.decide("r1", TS2, "user-dec/1", "delete",
                           original_disposition_decision_ref="x")
            entry = reg.decide("r1", TS2, "user-dec/1",
                               "delete")
            self.assertEqual(entry["status"], "PROCESSING")
            self.assertEqual(
                entry["release"]
                ["original_version_disposition"], "KEEP")


if __name__ == "__main__":
    unittest.main()
