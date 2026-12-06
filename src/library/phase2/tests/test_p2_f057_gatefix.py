"""Gate-fix regression tests (red-team gate on the F057
round: F-RT-5 / F-RT-6).

The gate attacked the F057 fix round's lab state with the
harnesses preserved at rt_scratch/f057/rt_f057_b.py (B5, B5b,
B6) and rt_f057_b5v.py. Two substantive breaks, both on the
RESUME / ADOPTION paths of StoredIngestor.ingest():

  F-RT-5 (F057-06 incomplete)  adoption took the revision
           from the file name (orphan) or the manifest's
           claim (placed entry) without consulting the formal
           D4 issuer. A planted orphan rec5__r7.bin with a
           matching body was adopted as revision 7 while the
           issuer's journal had issued nothing (last_issued
           0), and the next genuine version then took the
           issuer's 1 -- manifest sequence [7, 1]. A forged
           manifest entry at revision 7 with its file planted
           was adopted the same way.
           -> AdoptionValidationTest
  F-RT-6 (class D/I, INV-2 claim side)  the placed-entry
           path rewrote the catalog ACTIVE and returned
           success ("resumed") on the manifest's claim alone:
           delete the stored file, re-ingest, and ingest
           returned success while cross_check() reported the
           record incomplete and is_active() was False.
           -> StoredBytesVerifiedTest

The fix (stored_ingest.py): every adoption is validated
against the issuer's journal (history()); an un-issued
revision claim is an inconsistency and the ingest Fails
Closed. A placed entry's stored file is re-hashed through
read_hash() in the same operation; a missing file is
re-placed under the SAME already-issued revision, a present
but mismatched/unreadable file Fails Closed.

All data is synthetic. Every test in this file fails against
the pre-gate-fix code (evidence: phase2/evidence_f057/
before_gate_fix/stored_ingest.py and the round's
nonevacuity log).
"""
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from p2util import PHASE2  # noqa: E402

sys.path.insert(0, str(PHASE2.parent / "phase1"))
from stored_ingest import IngestError, StoredIngestor  # noqa: E402


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def _source(self, data=b"synthetic body\n" * 16,
                name="source.md"):
        src = self.dir / name
        src.write_bytes(data)
        return src

    def _manifest(self, layer):
        path = layer / "manifest.json"
        if not path.exists():
            return {"records": {}}
        return json.loads(path.read_text())


# ------------------------------------------------------------ F-RT-5 --

class AdoptionValidationTest(_Base):

    def test_orphan_file_with_unissued_revision_refused(self):
        # Gate harness B5, verbatim shape: an orphan stored
        # file claiming revision 7, body identical to the
        # source, NO manifest entry. Pre-fix this was adopted
        # as revision 7 (issuer last_issued stayed 0).
        body = b"version one body"
        src = self._source(body)
        layer = self.dir / "layer"
        ing = StoredIngestor(layer)
        (layer / "storage" / "rec5__r7.bin").write_bytes(body)
        with self.assertRaises(IngestError):
            ing.ingest("rec5", src, "synthetic-gatefix")
        # Nothing adopted: no manifest entry, not ACTIVE, the
        # issuer issued nothing.
        self.assertNotIn("rec5",
                         self._manifest(layer)["records"])
        self.assertFalse(ing.is_active("rec5"))
        self.assertEqual(
            ing.revision_issuer.last_issued("rec5"), 0)

    def test_no_7_1_sequence_after_orphan_refusal(self):
        # Gate harness B5b's shape, in its prevented form:
        # after the planted r7 orphan is refused and removed,
        # genuine versions take the issuer's sequence 1, 2 --
        # the manifest revision sequence is [1, 2], never
        # the gate's measured [7, 1].
        body = b"version one body"
        src = self._source(body)
        layer = self.dir / "layer"
        ing = StoredIngestor(layer)
        planted = layer / "storage" / "rec5__r7.bin"
        planted.write_bytes(body)
        with self.assertRaises(IngestError):
            ing.ingest("rec5", src, "synthetic-gatefix")
        planted.unlink()
        r1 = ing.ingest("rec5", src, "synthetic-gatefix")
        self.assertEqual(r1["revision"], 1)
        src2 = self._source(b"version two body",
                            name="source2.md")
        r2 = ing.ingest("rec5", src2, "synthetic-gatefix")
        self.assertEqual(r2["revision"], 2)
        revisions = [e["revision"] for e in
                     self._manifest(layer)["records"]["rec5"]]
        self.assertEqual(revisions, [1, 2])
        self.assertEqual(
            ing.revision_issuer.last_issued("rec5"), 2)
        self.assertTrue(ing.is_active("rec5"))

    def test_forged_manifest_entry_with_unissued_revision_refused(self):
        # Gate harness B5v, verbatim shape: a forged manifest
        # entry claiming revision 7 with the CORRECT hash,
        # plus the planted stored file. Pre-fix this was
        # adopted as revision 7 (issuer last_issued 0).
        body = b"body nine"
        src = self._source(body)
        layer = self.dir / "layer"
        ing = StoredIngestor(layer)
        (layer / "storage" / "rec9__r7.bin").write_bytes(body)
        (layer / "manifest.json").write_text(json.dumps(
            {"records": {"rec9": [{
                "revision": 7,
                "sha256_at_storage":
                    hashlib.sha256(body).hexdigest(),
                "stored_name": "rec9__r7.bin",
                "stored_at": "2030-01-01T00:00:00+00:00",
                "provenance": {"origin": "forged"}}]}}))
        with self.assertRaises(IngestError):
            ing.ingest("rec9", src, "synthetic-gatefix")
        self.assertFalse(ing.is_active("rec9"))
        self.assertEqual(
            ing.revision_issuer.last_issued("rec9"), 0)
        catalog_path = layer / "catalog.json"
        if catalog_path.exists():
            self.assertNotIn(
                "rec9",
                json.loads(catalog_path.read_text())["records"])

    def test_fully_forged_consistent_triple_refused(self):
        # The fast-path shape of the same break: manifest
        # entry + stored file + catalog ACTIVE all forged
        # consistently at revision 7, so cross_check alone
        # finds nothing wrong. Pre-fix the idempotent fast
        # path returned already_ingested at revision 7. The
        # journal check must refuse it.
        body = b"forged triple body"
        src = self._source(body)
        layer = self.dir / "layer"
        ing = StoredIngestor(layer)
        digest = hashlib.sha256(body).hexdigest()
        (layer / "storage" / "rec3__r7.bin").write_bytes(body)
        (layer / "manifest.json").write_text(json.dumps(
            {"records": {"rec3": [{
                "revision": 7,
                "sha256_at_storage": digest,
                "stored_name": "rec3__r7.bin",
                "stored_at": "2030-01-01T00:00:00+00:00",
                "provenance": {"origin": "forged"}}]}}))
        (layer / "catalog.json").write_text(json.dumps(
            {"records": {"rec3": {
                "state": "ACTIVE",
                "current_revision": 7,
                "sha256": digest,
                "stored_name": "rec3__r7.bin",
                "activated_at": "2030-01-01T00:00:00+00:00"}}}))
        with self.assertRaises(IngestError):
            ing.ingest("rec3", src, "synthetic-gatefix")
        self.assertEqual(
            ing.revision_issuer.last_issued("rec3"), 0)


# ------------------------------------------------------------ F-RT-6 --

class StoredBytesVerifiedTest(_Base):

    def test_deleted_stored_file_is_replaced_under_same_revision(self):
        # Gate harness B6, verbatim shape: ingest normally,
        # DELETE the stored file, re-ingest the same source.
        # Pre-fix the second ingest returned success
        # ("resumed") while the file stayed missing,
        # cross_check reported the record incomplete and
        # is_active() was False -- the success claim
        # contradicted the store's consistency state.
        body = b"body six"
        src = self._source(body)
        layer = self.dir / "layer"
        ing = StoredIngestor(layer)
        first = ing.ingest("rec6", src, "synthetic-gatefix")
        self.assertEqual(first["revision"], 1)
        stored_name = self._manifest(
            layer)["records"]["rec6"][0]["stored_name"]
        (layer / "storage" / stored_name).unlink()
        second = ing.ingest("rec6", src, "synthetic-gatefix")
        # Re-placed under the SAME already-issued revision:
        # no new issuance, the file exists again with the
        # verified bytes, and the three-way cross-check is
        # clean -- success and consistency now agree.
        self.assertEqual(second["status"], "resumed")
        self.assertEqual(second["revision"], 1)
        self.assertEqual(
            ing.revision_issuer.last_issued("rec6"), 1)
        restored = layer / "storage" / stored_name
        self.assertTrue(restored.exists())
        self.assertEqual(restored.read_bytes(), body)
        self.assertEqual(ing.cross_check()["incomplete"], [])
        self.assertTrue(ing.is_active("rec6"))

    def test_tampered_stored_file_fails_closed(self):
        # The placed file exists but its bytes no longer
        # match the manifest's sha256_at_storage: adoption
        # must Fail Closed -- never overwrite a placed
        # version, never claim ACTIVE over unverified bytes.
        # (Pre-fix this shape also returned "resumed"
        # success, because the file was never re-read.)
        body = b"body eight"
        src = self._source(body)
        layer = self.dir / "layer"
        ing = StoredIngestor(layer)
        ing.ingest("rec8", src, "synthetic-gatefix")
        stored_name = self._manifest(
            layer)["records"]["rec8"][0]["stored_name"]
        (layer / "storage" / stored_name).write_bytes(
            b"tampered body!")
        with self.assertRaises(IngestError):
            ing.ingest("rec8", src, "synthetic-gatefix")
        self.assertFalse(ing.is_active("rec8"))
        # The tampered bytes were NOT overwritten by the
        # refused ingest.
        self.assertEqual(
            (layer / "storage" / stored_name).read_bytes(),
            b"tampered body!")


if __name__ == "__main__":
    unittest.main()
