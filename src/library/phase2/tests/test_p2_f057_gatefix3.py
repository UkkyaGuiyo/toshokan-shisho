"""Gate-fix round 3 regression tests (red-team gate
RE-RECHECK on the F057 gate-fix rounds: F-RT-8).

The re-recheck gate (report:
rt_scratch/f057/red_team_report_f057_gate_rerecheck.md,
verdict DO NOT PROCEED) confirmed the F-RT-7 round's
claims in full -- and broke the seam its fix had
created:

  F-RT-8 (class D/I, minting by burn)  the F-RT-7
           fresh-placement guard ran AFTER issue()
           consumed the number. Gate harness W-e: a
           forged manifest entry claims revision 2 for
           body F (stored file planted).
             e1 ingesting F is refused (no journal
                record for revision 2) -- correct;
             e2 ingesting a GENUINE new body B2 issues
                revision 2, then hits the F-RT-7 guard
                and is refused -- the refusal is correct,
                but the journal now permanently records
                "revision 2 issued for recE", bound to
                (record, number) only, never to a body;
             e3 the retry lands at revision 3;
             e4 re-presenting F now SUCCEEDS (resumed/2):
                every adoption check passes, the catalog
                rolls back from ACTIVE/rev3 (genuine B2)
                to ACTIVE/rev2 (forged F), cross_check
                clean.
           The same laundering shape arises from a crash
           gap (issued, never placed -- D4 allows gaps)
           with no burn at all.

The fix (stored_ingest.py + phase1/revision_issuance.py,
two halves):

  (1) collision check BEFORE consumption -- the next
      number is peeked from the issuer's journal-verified
      counter (last_issued + 1); a manifest entry already
      naming it refuses the ingest BEFORE issue() runs,
      leaving the journal byte-unchanged. A refused
      ingest mints no journal state. The post-issuance
      F-RT-7 guard remains as a second layer.
  (2) issuance bound to the body -- fresh placement
      issues with body_sha256 = the verified source hash,
      and every adoption validation (idempotent fast
      path, placed entry, orphan) requires the journal's
      binding for the revision to EQUAL the claimed hash.
      A number issued for body X can never adopt body F,
      burned or crash-gapped alike. A legacy UNBOUND
      issuance proves the number only and Fails Closed
      on adoption (no implicit migration).

Marked flow divergence from the pre-fix W-e: with the
check before consumption, the genuine retry no longer
"lands at revision 3" -- it refuses again, without
burning, for as long as the forged entry occupies the
next number. Skipping over a manifested number would
require deliberately burning it, which is exactly the
minting this fix removes; the store stays Fail Closed
until an operator removes the forgery. The post-fix
W-e assertions below are the task's: F is refused at
every presentation, the catalog stays at the genuine
latest revision, and cross_check is clean about the
genuine state once the forgery is removed.

All data is synthetic. The F-RT-8 attack shapes (W-e
verbatim, the cleanup flow, both crash-gap forgery
halves, the unbound-legacy adoption) fail against the
pre-fix pair (evidence:
phase2/evidence_f057/before_gate_fix3/stored_ingest.py
SHA-256 0d3017df..., phase1/evidence_f057/
before_gate_fix3/revision_issuance.py SHA-256
b9968d02..., and the round's nonevacuity log). The
genuine halves of the crash-gap pairs, the two
preservation controls in LegitimateFlowsPreservedTest
and the duplicate-guard control pass on both pairs BY
DESIGN -- they pin the legitimate flows (genuine
crash-gap resume, multi-version ingest, F-RT-6 resume
/ re-place) and F-RT-7's uniqueness guard, which the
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

PROV = "synthetic-gatefix3"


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

    def _catalog(self, layer):
        path = layer / "catalog.json"
        if not path.exists():
            return {"records": {}}
        return json.loads(path.read_text())

    def _entry(self, revision, data, stored_name):
        return {"revision": revision,
                "sha256_at_storage": _sha(data),
                "stored_name": stored_name,
                "stored_at": "2030-01-01T00:00:00+00:00",
                "provenance": {"origin": "synthetic-gatefix3"}}

    def _journal_bytes(self, ing):
        return ing.revision_issuer.journal.read_bytes()

    def _forge_next(self, ing, layer, rid, body_f):
        """Plant the W-e forgery: a stored file and a
        manifest entry claiming the issuer's next
        revision for body F."""
        nxt = ing.revision_issuer.last_issued(rid) + 1
        name = "%s__r%d.bin" % (rid, nxt)
        (layer / "storage" / name).write_bytes(body_f)
        manifest = self._manifest(layer)
        manifest["records"].setdefault(rid, []).append(
            self._entry(nxt, body_f, name))
        (layer / "manifest.json").write_text(
            json.dumps(manifest))
        return nxt, name


# ------------------------------------------------------------ F-RT-8 --

class MintingByBurnTest(_Base):

    def test_w_e_shape_verbatim(self):
        # The gate's W-e harness shape, end to end.
        b1, b2, forged = (b"genuine one", b"genuine two",
                          b"FORGED body")
        layer = self.dir / "layer"
        ing = StoredIngestor(layer)
        ing.ingest("recE", self._source(b1, "we_1.txt"), PROV)
        self._forge_next(ing, layer, "recE", forged)

        # e1: the forged body is refused before any burn
        # (F-RT-5: revision 2 is not in the journal).
        with self.assertRaises(IngestError):
            ing.ingest("recE", self._source(forged, "we_f.txt"),
                       PROV)

        # e2: the genuine new body collides with the
        # forged entry at the next number -- refused
        # BEFORE the number is consumed. The journal is
        # byte-unchanged and last_issued is still 1: the
        # refusal mints nothing.
        journal_before = self._journal_bytes(ing)
        with self.assertRaises(IngestError):
            ing.ingest("recE", self._source(b2, "we_2.txt"),
                       PROV)
        self.assertEqual(self._journal_bytes(ing),
                         journal_before)
        self.assertEqual(
            ing.revision_issuer.last_issued("recE"), 1)
        entries = self._manifest(layer)["records"]["recE"]
        self.assertEqual(
            sum(1 for e in entries if e["revision"] == 2), 1)
        cat = self._catalog(layer)["records"]["recE"]
        self.assertEqual(cat["current_revision"], 1)
        self.assertEqual(cat["sha256"], _sha(b1))

        # e3 (post-fix flow, marked divergence): the retry
        # refuses again, still without burning -- the
        # forged entry still occupies the next number, and
        # skipping over it would require minting the burn
        # this fix removes.
        with self.assertRaises(IngestError):
            ing.ingest("recE", self._source(b2, "we_2b.txt"),
                       PROV)
        self.assertEqual(self._journal_bytes(ing),
                         journal_before)
        self.assertEqual(
            ing.revision_issuer.last_issued("recE"), 1)

        # e4: re-presenting F STILL refuses. There is no
        # burned issuance to launder it through, and the
        # catalog stays at the genuine latest revision.
        with self.assertRaises(IngestError):
            ing.ingest("recE", self._source(forged, "we_f2.txt"),
                       PROV)
        cat = self._catalog(layer)["records"]["recE"]
        self.assertEqual(cat["current_revision"], 1)
        self.assertEqual(cat["sha256"], _sha(b1))
        self.assertTrue(ing.is_active("recE"))

    def test_w_e_after_operator_cleanup(self):
        # Once an operator removes the forged entry and
        # its file, the genuine body ingests at revision 2
        # -- issued FOR B2 and bound to it -- and F, when
        # presented afterwards, can only ever become a NEW
        # revision issued for F itself (3), never an
        # adoption of revision 2. cross_check is clean
        # about the genuine state throughout.
        b1, b2, forged = (b"genuine one", b"genuine two",
                          b"FORGED body")
        layer = self.dir / "layer"
        ing = StoredIngestor(layer)
        ing.ingest("recE", self._source(b1, "c1.txt"), PROV)
        nxt, name = self._forge_next(ing, layer, "recE", forged)
        with self.assertRaises(IngestError):
            ing.ingest("recE", self._source(b2, "c2.txt"), PROV)
        # Operator cleanup of the forgery.
        manifest = self._manifest(layer)
        manifest["records"]["recE"] = [
            e for e in manifest["records"]["recE"]
            if e["revision"] != nxt]
        (layer / "manifest.json").write_text(
            json.dumps(manifest))
        (layer / "storage" / name).unlink()

        result = ing.ingest("recE", self._source(b2, "c2b.txt"),
                            PROV)
        self.assertEqual(result["status"], "ingested")
        self.assertEqual(result["revision"], 2)
        self.assertEqual(
            ing.revision_issuer.issue_binding("recE", 2),
            _sha(b2))
        check = ing.cross_check()
        self.assertEqual(check["incomplete"], [])
        self.assertTrue(ing.is_active("recE"))

        result = ing.ingest("recE",
                            self._source(forged, "cf.txt"), PROV)
        self.assertEqual(result["status"], "ingested")
        self.assertEqual(result["revision"], 3)
        cat = self._catalog(layer)["records"]["recE"]
        self.assertEqual(cat["current_revision"], 3)
        self.assertEqual(
            ing.revision_issuer.issue_binding("recE", 2),
            _sha(b2))

    def test_crash_gap_forged_entry_refused(self):
        # Crash gap, no burn: the issuer issued revision 1
        # FOR body X (bound), then the process died before
        # placement -- the journal holds the issuance, the
        # store holds nothing. A forged manifest entry +
        # stored file at revision 1 for body F must NOT be
        # adopted: the number was issued, but for X.
        body_x, body_f = b"crash gap genuine", b"crash gap FORGED"
        layer = self.dir / "layer"
        ing = StoredIngestor(layer)
        self.assertEqual(
            ing.revision_issuer.issue(
                "recG", body_sha256=_sha(body_x)), 1)
        name = "recG__r1.bin"
        (layer / "storage" / name).write_bytes(body_f)
        (layer / "manifest.json").write_text(json.dumps(
            {"records": {"recG": [
                self._entry(1, body_f, name)]}}))
        manifest_before = (layer / "manifest.json").read_bytes()
        with self.assertRaises(IngestError):
            ing.ingest("recG", self._source(body_f, "g_f.txt"),
                       PROV)
        self.assertEqual((layer / "manifest.json").read_bytes(),
                         manifest_before)
        self.assertFalse(
            (layer / "catalog.json").exists())
        self.assertFalse(ing.is_active("recG"))

    def test_crash_gap_genuine_body_resumes(self):
        # The same crash gap, but the planted entry + file
        # name the body the number was actually issued
        # for: the placed path resumes and finishes the
        # record. The binding distinguishes the genuine
        # residue of a crash from a forgery at the same
        # number.
        body_x = b"crash gap genuine"
        layer = self.dir / "layer"
        ing = StoredIngestor(layer)
        self.assertEqual(
            ing.revision_issuer.issue(
                "recG", body_sha256=_sha(body_x)), 1)
        name = "recG__r1.bin"
        (layer / "storage" / name).write_bytes(body_x)
        (layer / "manifest.json").write_text(json.dumps(
            {"records": {"recG": [
                self._entry(1, body_x, name)]}}))
        result = ing.ingest("recG",
                             self._source(body_x, "g_x.txt"),
                             PROV)
        self.assertEqual(result["status"], "resumed")
        self.assertEqual(result["revision"], 1)
        self.assertEqual(ing.cross_check()["incomplete"], [])
        self.assertTrue(ing.is_active("recG"))

    def test_crash_gap_orphan_forgery_refused(self):
        # Crash gap with NO manifest entry: an orphan file
        # holding F under the gapped number must not be
        # adopted either (the orphan path validates the
        # binding too); the genuine orphan X is adopted.
        body_x, body_f = b"gap orphan genuine", b"gap orphan FORGED"
        layer = self.dir / "layer"
        ing = StoredIngestor(layer)
        self.assertEqual(
            ing.revision_issuer.issue(
                "recH", body_sha256=_sha(body_x)), 1)
        name = "recH__r1.bin"
        (layer / "storage" / name).write_bytes(body_f)
        with self.assertRaises(IngestError):
            ing.ingest("recH", self._source(body_f, "h_f.txt"),
                       PROV)
        self.assertFalse(
            (layer / "manifest.json").exists())
        (layer / "storage" / name).write_bytes(body_x)
        result = ing.ingest("recH",
                            self._source(body_x, "h_x.txt"),
                            PROV)
        self.assertEqual(result["status"], "resumed")
        self.assertEqual(result["revision"], 1)
        self.assertTrue(ing.is_active("recH"))

    def test_unbound_legacy_issuance_fails_closed_on_adoption(self):
        # Legacy shape: revision 1 issued UNBOUND (the
        # pre-F-RT-8 journal), with a fully self-consistent
        # placed entry + file + the genuine body offered.
        # The number is journal-proven, but no body is:
        # adoption Fails Closed rather than silently
        # trusting the unbound issuance. No implicit
        # migration, no retro-binding.
        body = b"legacy unbound body"
        layer = self.dir / "layer"
        ing = StoredIngestor(layer)
        self.assertEqual(ing.revision_issuer.issue("recL"), 1)
        name = "recL__r1.bin"
        (layer / "storage" / name).write_bytes(body)
        (layer / "manifest.json").write_text(json.dumps(
            {"records": {"recL": [
                self._entry(1, body, name)]}}))
        with self.assertRaises(IngestError):
            ing.ingest("recL", self._source(body, "l.txt"),
                       PROV)
        self.assertFalse(ing.is_active("recL"))
        self.assertIsNone(
            ing.revision_issuer.issue_binding("recL", 1))


# --------------------------------------- legitimate flows preserved --

class LegitimateFlowsPreservedTest(_Base):
    """Declared preservation controls: these pass on the
    pre-fix pair too, BY DESIGN. They pin the contracts
    the F-RT-8 fix must not break."""

    def test_multi_version_ingest_unaffected(self):
        layer = self.dir / "layer"
        ing = StoredIngestor(layer)
        r1 = ing.ingest("recM", self._source(b"v1", "m1.txt"),
                        PROV)
        r2 = ing.ingest("recM", self._source(b"v2", "m2.txt"),
                        PROV)
        self.assertEqual((r1["revision"], r2["revision"]),
                         (1, 2))
        again = ing.ingest("recM",
                           self._source(b"v2", "m2b.txt"), PROV)
        self.assertEqual(again["status"], "already_ingested")
        self.assertEqual(again["revision"], 2)
        self.assertEqual(ing.cross_check()["incomplete"], [])
        self.assertTrue(ing.is_active("recM"))

    def test_f_rt6_resume_and_replace_unaffected(self):
        # F-RT-6: a placed entry whose stored file is
        # MISSING is re-placed under the same issued
        # revision from the verified source bytes, then
        # claimed. The issuance here is the ingestor's own
        # (bound since this round), so the resume proceeds.
        body = b"resume replace body"
        layer = self.dir / "layer"
        ing = StoredIngestor(layer)
        ing.ingest("recR", self._source(body, "r1.txt"), PROV)
        name = self._manifest(
            layer)["records"]["recR"][0]["stored_name"]
        (layer / "storage" / name).unlink()
        (layer / "catalog.json").unlink()
        result = ing.ingest("recR",
                            self._source(body, "r2.txt"), PROV)
        self.assertEqual(result["status"], "resumed")
        self.assertEqual(result["revision"], 1)
        self.assertEqual(ing.cross_check()["incomplete"], [])
        self.assertTrue(ing.is_active("recR"))

    def test_duplicate_guard_still_fires_with_valid_binding(self):
        # F-RT-7's uniqueness guard, isolated from the
        # binding layer: revision 1 issued BOUND to the
        # body, placed, manifested -- then a duplicate
        # entry for revision 1 (same hash) is seeded.
        # The binding check passes; the duplicate guard
        # must be what refuses adoption.
        body = b"dup bound body"
        layer = self.dir / "layer"
        ing = StoredIngestor(layer)
        ing.ingest("recD", self._source(body, "d1.txt"), PROV)
        manifest = self._manifest(layer)
        entry = manifest["records"]["recD"][0]
        manifest["records"]["recD"].append(dict(entry))
        (layer / "manifest.json").write_text(
            json.dumps(manifest))
        (layer / "catalog.json").unlink()
        with self.assertRaises(IngestError):
            ing.ingest("recD", self._source(body, "d2.txt"),
                       PROV)
        self.assertFalse(ing.is_active("recD"))


if __name__ == "__main__":
    unittest.main()
