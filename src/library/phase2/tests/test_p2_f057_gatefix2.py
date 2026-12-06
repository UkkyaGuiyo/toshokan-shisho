"""Gate-fix round 2 regression tests (red-team gate
RE-CHECK on the F057 gate-fix round: F-RT-7).

The re-check gate (report:
rt_scratch/f057/red_team_report_f057_gate_recheck.md,
verdict DO NOT PROCEED) confirmed F-RT-5 / F-RT-6 / OBS-1
fixed, but broke the seam the gate-fix round had not
validated: the MANIFEST's own existing claims.

  F-RT-7 (class D/I)  the orphan-adoption path validated
           the revision against the issuer's journal
           (F-RT-5) and the placed-entry path re-hashed
           the stored bytes (F-RT-6), but NEITHER checked
           whether a manifest entry already exists for
           (record_id, revision). Gate repro V-d2:
           revision 1 issued + placed + manifested for
           body X; the stored file is deleted and a
           same-named file with body Y planted; ingesting
           Y returned success ("resumed", revision 1),
           the manifest gained a SECOND revision-1 entry
           (hash Y), and the catalog's sha256 was rewritten
           to sha(Y) -- the bytes an issued revision names
           were replaced under the same revision number.
           Compounding it, cross_check() built
           {revision: entry} by dict overwrite, so the
           later duplicate hid the earlier one and the
           corrupted store still read ACTIVE / clean.

The fix (stored_ingest.py, defense in depth):

  write side -- every path that creates or adopts a
  manifest entry for a revision refuses when the manifest
  already names that (record_id, revision):
    * orphan adoption: ANY existing entry for the
      revision -> IngestError (a matching-hash entry
      would have been adopted as the placed version, so
      an entry still present at this point necessarily
      names a different body);
    * placed-entry adoption: the candidate must be the
      UNIQUE entry for its revision; duplicates ->
      IngestError;
    * idempotent fast path: the matching entry must
      likewise be unique for its revision;
    * fresh placement: the freshly issued revision must
      not already be manifested (forged entry at the
      next number / journal-rollback shape) ->
      IngestError, no duplicate appended.
  verification side -- cross_check() reports duplicate
  (record_id, revision) manifest entries as a problem in
  itself, so a pre-existing duplicate state is incomplete
  and never reads ACTIVE, even when every individual
  check would pass under dict overwrite.

All data is synthetic. The four F-RT-7 tests fail against
the pre-fix code (evidence:
phase2/evidence_f057/before_gate_fix2/stored_ingest.py,
SHA-256 cc76cee7..., and the round's nonevacuity log);
the two resume-preservation tests pass on both versions
BY DESIGN -- they pin the legitimate F-RT-6 resume /
re-placement and crash-after-step-6 orphan contracts the
fix must not break.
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


def _sha(data):
    return hashlib.sha256(data).hexdigest()


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def _source(self, data, name="source.md"):
        src = self.dir / name
        src.write_bytes(data)
        return src

    def _manifest(self, layer):
        path = layer / "manifest.json"
        if not path.exists():
            return {"records": {}}
        return json.loads(path.read_text())

    def _entry(self, revision, data, stored_name):
        return {"revision": revision,
                "sha256_at_storage": _sha(data),
                "stored_name": stored_name,
                "stored_at": "2030-01-01T00:00:00+00:00",
                "provenance": {"origin": "synthetic-gatefix2"}}


# ------------------------------------------------------------ F-RT-7 --

class ManifestRevisionUniquenessTest(_Base):

    def test_orphan_adoption_refused_when_revision_already_manifested(self):
        # Gate harness V-d2, verbatim shape: revision 1
        # issued + placed + manifested for body X. The
        # stored file is deleted and a same-named file
        # with body Y planted; the source offered is Y.
        # The orphan's hash matches the source and its
        # revision IS journal-issued -- but revision 1
        # already names body X in the manifest. Pre-fix
        # this returned resumed/1, appended a second r1
        # entry (hash Y) and rewrote the catalog sha to
        # sha(Y).
        body_x = b"vd2 original body"
        body_y = b"vd2 REPLACED body!"
        layer = self.dir / "layer"
        ing = StoredIngestor(layer)
        ing.ingest("recD2", self._source(body_x, "x.txt"),
                   "synthetic-gatefix2")
        manifest_before = (layer / "manifest.json").read_bytes()
        catalog_before = (layer / "catalog.json").read_bytes()
        stored_name = self._manifest(
            layer)["records"]["recD2"][0]["stored_name"]
        (layer / "storage" / stored_name).unlink()
        (layer / "storage" / stored_name).write_bytes(body_y)
        with self.assertRaises(IngestError):
            ing.ingest("recD2", self._source(body_y, "y.txt"),
                       "synthetic-gatefix2")
        # Nothing adopted, nothing rewritten: manifest and
        # catalog are byte-identical, exactly one r1 entry
        # remains and it still names body X.
        self.assertEqual((layer / "manifest.json").read_bytes(),
                         manifest_before)
        self.assertEqual((layer / "catalog.json").read_bytes(),
                         catalog_before)
        entries = self._manifest(layer)["records"]["recD2"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["sha256_at_storage"],
                         _sha(body_x))

    def test_cross_check_reports_duplicate_revision_entries(self):
        # The corrupt state V-d2 leaves behind, seeded by
        # hand: TWO manifest entries for revision 1 (hash
        # X, then hash Y), the stored file holding Y, the
        # catalog ACTIVE at revision 1 with sha(Y). Every
        # individual check passes under dict overwrite
        # (the later entry hides the earlier one), so
        # pre-fix cross_check reported the record clean /
        # ACTIVE. The duplication ITSELF must be reported.
        body_x = b"dup check body X"
        body_y = b"dup check body Y"
        layer = self.dir / "layer"
        ing = StoredIngestor(layer)
        name = "recDup__r1.bin"
        (layer / "storage" / name).write_bytes(body_y)
        (layer / "manifest.json").write_text(json.dumps(
            {"records": {"recDup": [
                self._entry(1, body_x, name),
                self._entry(1, body_y, name)]}}))
        (layer / "catalog.json").write_text(json.dumps(
            {"records": {"recDup": {
                "state": "ACTIVE",
                "current_revision": 1,
                "sha256": _sha(body_y),
                "stored_name": name,
                "activated_at": "2030-01-01T00:00:00+00:00"}}}))
        check = ing.cross_check()
        self.assertIn("recDup", check["incomplete"])
        self.assertTrue(
            any("duplicate" in p
                for p in check["details"]["recDup"]),
            check["details"].get("recDup"))
        self.assertFalse(ing.is_active("recDup"))

    def test_placed_path_refused_with_duplicate_entries(self):
        # Two manifest entries for revision 1, BOTH with
        # the source's hash, the stored file present and
        # matching, the catalog not yet written (the
        # crash-between-7-and-8 resume shape, duplicated).
        # The placed candidate is not the unique entry for
        # its revision: adoption must Fail Closed rather
        # than bless one of the duplicates. Pre-fix this
        # resumed successfully and wrote the catalog.
        body = b"dup placed body"
        layer = self.dir / "layer"
        ing = StoredIngestor(layer)
        self.assertEqual(
            ing.revision_issuer.issue("recP"), 1)
        name = "recP__r1.bin"
        (layer / "storage" / name).write_bytes(body)
        entry = self._entry(1, body, name)
        (layer / "manifest.json").write_text(json.dumps(
            {"records": {"recP": [dict(entry), dict(entry)]}}))
        with self.assertRaises(IngestError):
            ing.ingest("recP", self._source(body),
                       "synthetic-gatefix2")
        catalog_path = layer / "catalog.json"
        if catalog_path.exists():
            self.assertNotIn(
                "recP",
                json.loads(catalog_path.read_text())["records"])
        self.assertFalse(ing.is_active("recP"))

    def test_fresh_placement_refused_when_issued_revision_already_manifested(self):
        # A forged manifest entry already names revision 1
        # (hash of body Z, no stored file planted). A
        # genuine new ingestion takes the issuer's next
        # number -- which is 1 -- and must NOT append a
        # second entry for the already-named revision.
        # Pre-fix the fresh placement appended a duplicate
        # r1 entry and returned success.
        body_z = b"forged claim body"
        body_w = b"genuine new body"
        layer = self.dir / "layer"
        ing = StoredIngestor(layer)
        (layer / "manifest.json").write_text(json.dumps(
            {"records": {"recF": [
                self._entry(1, body_z, "recF__r1.bin")]}}))
        manifest_before = (layer / "manifest.json").read_bytes()
        with self.assertRaises(IngestError):
            ing.ingest("recF", self._source(body_w),
                       "synthetic-gatefix2")
        self.assertEqual((layer / "manifest.json").read_bytes(),
                         manifest_before)
        self.assertFalse(
            (layer / "storage" / "recF__r1.bin").exists())
        self.assertFalse(ing.is_active("recF"))


# --------------------------------------- legitimate resume preserved --

class LegitimateResumePreservedTest(_Base):
    """Declared preservation controls: these pass on the
    pre-fix code too, BY DESIGN. They pin the contracts
    the F-RT-7 guards must not break -- a manifest entry
    that exists for the revision with the SAME hash is
    the legitimate resume path (F-RT-6), and an orphan
    with NO manifest entry is the legitimate
    crash-after-step-6 adoption."""

    def test_placed_resume_existing_entry_same_hash(self):
        # Manifest entry for revision 1 with the source's
        # hash, stored file present and matching, catalog
        # not yet written (crash between steps 7 and 8):
        # the placed path resumes and finishes the record.
        body = b"resume placed body"
        layer = self.dir / "layer"
        ing = StoredIngestor(layer)
        # CONTRACT CHANGE (F-RT-8, gate fix round 3,
        # marked): the setup issuance is now BOUND to the
        # body -- issue("recR", body_sha256=sha(body)) --
        # where this test originally issued unbound. The
        # asserted outcome is unchanged (the placed resume
        # completes the record); what changed is what a
        # legitimate issuance must carry. Reason: F-RT-8
        # binds issuance to the body it was issued for,
        # and an UNBOUND issuance -- the shape pre-F-RT-8
        # code (or this test's original setup) produced --
        # now Fails Closed on every adoption path, by
        # design. The bound call below is exactly the
        # issuance the current ingestor itself performs,
        # so the hand-built state remains the state its
        # own crash window (between steps 7 and 8) leaves.
        self.assertEqual(
            ing.revision_issuer.issue(
                "recR", body_sha256=_sha(body)), 1)
        name = "recR__r1.bin"
        (layer / "storage" / name).write_bytes(body)
        (layer / "manifest.json").write_text(json.dumps(
            {"records": {"recR": [self._entry(1, body, name)]}}))
        result = ing.ingest("recR", self._source(body),
                            "synthetic-gatefix2")
        self.assertEqual(result["status"], "resumed")
        self.assertEqual(result["revision"], 1)
        self.assertEqual(
            len(self._manifest(layer)["records"]["recR"]), 1)
        self.assertEqual(ing.cross_check()["incomplete"], [])
        self.assertTrue(ing.is_active("recR"))

    def test_orphan_adoption_without_manifest_entry(self):
        # Crash after step 6, legitimately: revision 1
        # issued and the file placed, but NO manifest
        # entry exists. Orphan adoption proceeds -- the
        # F-RT-7 guard fires only when an entry for the
        # revision is already present.
        body = b"orphan legit body"
        layer = self.dir / "layer"
        ing = StoredIngestor(layer)
        # CONTRACT CHANGE (F-RT-8, gate fix round 3,
        # marked): setup issuance now BOUND to the body,
        # as in test_placed_resume_existing_entry_same_hash
        # above -- same reason, same unchanged outcome
        # (orphan adoption proceeds). An unbound issuance
        # is a legacy shape that now Fails Closed on the
        # adoption paths; the bound call reproduces the
        # issuance the current ingestor performs before
        # its step-6 placement, so this remains the state
        # a crash after step 6 legitimately leaves.
        self.assertEqual(
            ing.revision_issuer.issue(
                "recO", body_sha256=_sha(body)), 1)
        (layer / "storage" / "recO__r1.bin").write_bytes(body)
        result = ing.ingest("recO", self._source(body),
                            "synthetic-gatefix2")
        self.assertEqual(result["status"], "resumed")
        self.assertEqual(result["revision"], 1)
        self.assertEqual(
            len(self._manifest(layer)["records"]["recO"]), 1)
        self.assertEqual(ing.cross_check()["incomplete"], [])
        self.assertTrue(ing.is_active("recO"))


if __name__ == "__main__":
    unittest.main()
