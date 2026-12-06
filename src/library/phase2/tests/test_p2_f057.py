"""F057 regression tests (design-review, sections 3-5).

  F057-03  the REAL ingestion paths route through the
           approved components: her exact repro -- a
           67,108,865-byte synthetic file through
           StoredIngestor.ingest() -- must be REFUSED
           (UNAVAILABLE via the capped read), never stored,
           never ACTIVE. Allowed-root refusal likewise.
           Plus the class-J static sweep: no direct body
           reads remain in the ingestion / measurement
           drivers beyond the accounted own-state exception.
  F057-06  revision responsibility is unified in the formal
           D4 issuer: the ingestor never derives a revision
           from the manifest (max+1), an issue-then-crash
           sequence resumes on the placed revision without
           reissuing it, and a second version takes the
           issuer's next number.

All data is synthetic.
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


# ------------------------------------------------------------ F057-03 --

class StoredIngestCappedPathTest(_Base):

    def test_her_repro_67108865_bytes_refused(self):
        # Her exact repro (review R57, F057-03): a synthetic file
        # of 67,108,865 bytes (per-file cap + 1) ingested
        # through StoredIngestor. Pre-fix this was INGESTED
        # and the catalog went ACTIVE, because step 1 used
        # read_bytes() and never saw the cap.
        src = self.dir / "big.bin"
        block = b"\0" * (1 << 20)
        with open(src, "wb") as f:
            for _ in range(64):
                f.write(block)
            f.write(b"x")
        self.assertEqual(src.stat().st_size, 67_108_865)
        ing = StoredIngestor(self.dir / "layer")
        with self.assertRaises(IngestError) as cm:
            ing.ingest("rec-big", src, "synthetic-f057")
        self.assertIn("UNAVAILABLE", str(cm.exception))
        self.assertIn("over_limit: file_size=67108865",
                      str(cm.exception))
        # Nothing stored, nothing reflected, never ACTIVE.
        self.assertEqual(
            list((self.dir / "layer" / "storage").iterdir()), [])
        self.assertFalse(ing.is_active("rec-big"))
        check = ing.cross_check()
        self.assertNotIn("rec-big", check["active"])

    def test_source_outside_allowed_roots_refused(self):
        src = self._source()
        other = self.dir / "elsewhere"
        other.mkdir()
        ing = StoredIngestor(self.dir / "layer",
                             allowed_source_roots=[other])
        with self.assertRaises(IngestError):
            ing.ingest("rec-1", src, "synthetic-f057")
        self.assertFalse(ing.is_active("rec-1"))
        self.assertEqual(
            list((self.dir / "layer" / "storage").iterdir()), [])

    def test_validated_source_ingests_and_activates(self):
        data = b"validated body\n" * 32
        src = self._source(data)
        ing = StoredIngestor(self.dir / "layer",
                             allowed_source_roots=[self.dir])
        result = ing.ingest("rec-1", src, "synthetic-f057")
        self.assertEqual(result["status"], "ingested")
        self.assertEqual(result["sha256"],
                         hashlib.sha256(data).hexdigest())
        self.assertTrue(ing.is_active("rec-1"))

    def test_class_j_no_direct_body_reads_in_drivers(self):
        # Class J sweep (red-team checklist): every real
        # processing path in the ingestion / measurement
        # drivers routes through the approved read components.
        # The ONE accounted exception is stored_ingest's
        # _read_json function, which reads the store's OWN
        # manifest / catalog bookkeeping files (written by
        # that same module), never a source or a stored body;
        # lines inside that function's span are the exception.
        def function_span(lines, header):
            start = next(i for i, l in enumerate(lines)
                         if l.startswith(header))
            end = next((i for i in range(start + 1, len(lines))
                        if lines[i].startswith(("def ", "class "))),
                       len(lines))
            return set(range(start, end))

        for name in ("stored_ingest.py", "real_data_trial.py",
                     "d6d7_harness.py"):
            lines = (PHASE2 / name).read_text(
                encoding="utf-8").splitlines()
            allowed = set()
            if name == "stored_ingest.py":
                allowed = function_span(lines, "def _read_json")
            offenders = [(i + 1, l.strip())
                         for i, l in enumerate(lines)
                         if i not in allowed
                         and ("read_bytes()" in l
                              or ".read_text(" in l)]
            self.assertEqual(offenders, [],
                             "%s: unaccounted direct reads %r"
                             % (name, offenders))


# ------------------------------------------------------------ F057-06 --

class RevisionResponsibilityTest(_Base):

    def test_ingestor_never_derives_revision_from_manifest(self):
        # Forge a manifest entry claiming revision 7 (its
        # stored file does not exist). Pre-F057 the ingestor
        # computed max+1 = 8 from the manifest. The formal
        # issuer, fresh, must decide: revision 1.
        layer = self.dir / "layer"
        ing = StoredIngestor(layer)
        (layer / "manifest.json").write_text(json.dumps(
            {"records": {"rec-1": [{
                "revision": 7,
                "sha256_at_storage": "0" * 64,
                "stored_name": "rec-1__r7.bin",
                "stored_at": "2030-01-04T00:00:00+09:00",
                "provenance": "forged"}]}}))
        src = self._source()
        result = ing.ingest("rec-1", src, "synthetic-f057")
        self.assertEqual(result["revision"], 1)
        self.assertEqual(
            ing.revision_issuer.last_issued("rec-1"), 1)
        self.assertFalse(
            (layer / "storage" / "rec-1__r8.bin").exists())
        self.assertTrue(
            (layer / "storage" / "rec-1__r1.bin").exists())

    def test_issue_then_crash_resumes_on_placed_revision(self):
        # Crash after step 6: revision 1 was issued AND placed,
        # but the manifest was never written. The resume must
        # adopt the placed revision (no reissue, no duplicate
        # version); a later changed body takes the issuer's
        # next number, 2.
        ing = StoredIngestor(self.dir / "layer")
        src = self._source()

        def crash_at_6(name):
            if name == "after_step6":
                raise RuntimeError("synthetic crash")

        with self.assertRaises(RuntimeError):
            ing.ingest("rec-1", src, "synthetic-f057",
                       _crash_hook=crash_at_6)
        self.assertEqual(
            ing.revision_issuer.last_issued("rec-1"), 1)
        result = ing.ingest("rec-1", src, "synthetic-f057")
        self.assertEqual(result["status"], "resumed")
        self.assertEqual(result["revision"], 1)
        self.assertEqual(
            ing.revision_issuer.last_issued("rec-1"), 1)
        stored = list((self.dir / "layer" / "storage").iterdir())
        self.assertEqual(len(stored), 1)
        self.assertTrue(ing.is_active("rec-1"))
        # Second version: the issuer's next number.
        src2 = self._source(b"changed body\n" * 16,
                            name="source2.md")
        result2 = ing.ingest("rec-1", src2, "synthetic-f057")
        self.assertEqual(result2["revision"], 2)
        self.assertEqual(
            ing.revision_issuer.last_issued("rec-1"), 2)

    def test_second_version_uses_issuer_sequence(self):
        ing = StoredIngestor(self.dir / "layer")
        r1 = ing.ingest("rec-1", self._source(), "synthetic")
        r2 = ing.ingest(
            "rec-1",
            self._source(b"second body\n" * 16, name="s2.md"),
            "synthetic")
        self.assertEqual((r1["revision"], r2["revision"]), (1, 2))
        manifest = json.loads(
            (self.dir / "layer" / "manifest.json").read_text())
        revisions = [e["revision"]
                     for e in manifest["records"]["rec-1"]]
        self.assertEqual(revisions, [1, 2])
        self.assertTrue(ing.is_active("rec-1"))


if __name__ == "__main__":
    unittest.main()
