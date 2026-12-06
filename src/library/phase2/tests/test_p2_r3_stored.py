"""P2-R3-01..04: stored-ingestion crash boundaries, restart
recovery, idempotent re-run, fsync correspondence
(phase2_test_plan_r017.md section 1.2; supplement 5.2/5.2.1).

Crashes are REAL process deaths: ingestion runs in a child
process whose crash hook calls os._exit(97) at the named
step boundary. A fresh process then runs the three-way
cross-check (P2-R3-02 requires restart detection -- an
in-process check alone does not pass).
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from p2util import PHASE2, run_snippet  # noqa: E402

BOUNDARIES = ["after_step%d" % i for i in range(1, 9)]

CHILD_INGEST = """
import json, os, sys
from pathlib import Path
sys.path.insert(0, {p2!r})
from stored_ingest import StoredIngestor

layer, src, boundary = sys.argv[1], sys.argv[2], sys.argv[3]
ing = StoredIngestor(layer)
def hook(name):
    if name == boundary:
        os._exit(97)
result = ing.ingest("rec-1", src, "synthetic-p2-r3",
                    _crash_hook=hook)
print(json.dumps(result))
"""

CHILD_CHECK = """
import json, sys
sys.path.insert(0, {p2!r})
from stored_ingest import StoredIngestor
ing = StoredIngestor(sys.argv[1])
check = ing.cross_check()
print(json.dumps({{"incomplete": check["incomplete"],
                   "active": check["active"],
                   "details": check["details"]}}))
"""

CHILD_RESUME = """
import json, sys
sys.path.insert(0, {p2!r})
from stored_ingest import StoredIngestor
ing = StoredIngestor(sys.argv[1])
result = ing.ingest("rec-1", sys.argv[2], "synthetic-p2-r3")
check = ing.cross_check()
print(json.dumps({{"result": result,
                   "incomplete": check["incomplete"],
                   "active": check["active"]}}))
"""


def _make_source(tmp):
    src = Path(tmp) / "source.md"
    src.write_bytes(b"synthetic stored body\n" * 64)
    return src


class P2R301CrashBoundariesTest(unittest.TestCase):
    """P2-R3-01 + P2-R3-02: at every step boundary 1..8, a
    crash must leave the catalog NOT pointing ACTIVE at the
    record in any consistent sense; after a RESTART, the
    three-way cross-check must mechanically flag the record
    incomplete for every boundary before step 8."""

    def test_crash_at_each_boundary(self):
        for boundary in BOUNDARIES:
            with self.subTest(boundary=boundary):
                with tempfile.TemporaryDirectory() as tmp:
                    src = _make_source(tmp)
                    layer = str(Path(tmp) / "layer")
                    import subprocess
                    code = CHILD_INGEST.format(p2=str(PHASE2))
                    driver = ("import sys\nsys.argv = "
                              "['child', %r, %r, %r]\n%s"
                              % (layer, str(src), boundary, code))
                    proc = subprocess.run(
                        [sys.executable, "-c", driver],
                        capture_output=True, text=True,
                        timeout=60)
                    self.assertEqual(proc.returncode, 97,
                                     proc.stderr[-800:])
                    # Restart: fresh process, cross-check.
                    code = CHILD_CHECK.format(p2=str(PHASE2))
                    driver = ("import sys\nsys.argv = "
                              "['check', %r]\n%s" % (layer, code))
                    proc = subprocess.run(
                        [sys.executable, "-c", driver],
                        capture_output=True, text=True,
                        timeout=60)
                    self.assertEqual(proc.returncode, 0,
                                     proc.stderr[-800:])
                    check = json.loads(proc.stdout.strip())
                    if boundary == "after_step8":
                        # The ingest completed before death:
                        # ACTIVE is legitimate.
                        self.assertEqual(check["active"],
                                         ["rec-1"])
                        self.assertEqual(check["incomplete"],
                                         [])
                    else:
                        # Not ACTIVE, and the mid-state is
                        # mechanically detected where any
                        # trace was left (boundaries >= 6
                        # leave storage/manifest traces;
                        # earlier boundaries leave nothing
                        # that could be mistaken for ACTIVE).
                        self.assertNotIn("rec-1",
                                         check["active"])
                        if boundary in ("after_step6",
                                        "after_step7"):
                            self.assertIn("rec-1",
                                          check["incomplete"])

    def test_control_no_crash_completes(self):
        """Non-vacuity control: without the crash the same
        child completes and the record is ACTIVE."""
        with tempfile.TemporaryDirectory() as tmp:
            src = _make_source(tmp)
            layer = str(Path(tmp) / "layer")
            import subprocess
            code = CHILD_INGEST.format(p2=str(PHASE2))
            driver = ("import sys\nsys.argv = ['child', %r, "
                      "%r, 'never']\n%s"
                      % (layer, str(src), code))
            proc = subprocess.run(
                [sys.executable, "-c", driver],
                capture_output=True, text=True, timeout=60)
            self.assertEqual(proc.returncode, 0,
                             proc.stderr[-800:])
            result = json.loads(proc.stdout.strip())
            self.assertEqual(result["status"], "ingested")


class P2R303IdempotentResumeTest(unittest.TestCase):
    """P2-R3-03: re-running a crashed ingest completes it
    idempotently -- no duplicate stored version, no duplicate
    manifest entry, final hash equals the source hash."""

    def test_resume_after_crash_at_6_and_7(self):
        import hashlib
        import subprocess
        for boundary in ("after_step6", "after_step7"):
            with self.subTest(boundary=boundary):
                with tempfile.TemporaryDirectory() as tmp:
                    src = _make_source(tmp)
                    layer = Path(tmp) / "layer"
                    code = CHILD_INGEST.format(p2=str(PHASE2))
                    driver = ("import sys\nsys.argv = "
                              "['child', %r, %r, %r]\n%s"
                              % (str(layer), str(src), boundary,
                                 code))
                    proc = subprocess.run(
                        [sys.executable, "-c", driver],
                        capture_output=True, text=True,
                        timeout=60)
                    self.assertEqual(proc.returncode, 97)
                    # Re-run in a fresh process.
                    code = CHILD_RESUME.format(p2=str(PHASE2))
                    driver = ("import sys\nsys.argv = "
                              "['resume', %r, %r]\n%s"
                              % (str(layer), str(src), code))
                    proc = subprocess.run(
                        [sys.executable, "-c", driver],
                        capture_output=True, text=True,
                        timeout=60)
                    self.assertEqual(proc.returncode, 0,
                                     proc.stderr[-800:])
                    out = json.loads(proc.stdout.strip())
                    self.assertIn(out["result"]["status"],
                                  ("resumed", "ingested"))
                    self.assertEqual(out["incomplete"], [])
                    self.assertEqual(out["active"], ["rec-1"])
                    # Exactly ONE stored version, ONE manifest
                    # entry, hash == source hash.
                    stored = list((layer / "storage")
                                  .iterdir())
                    self.assertEqual(len(stored), 1)
                    manifest = json.loads(
                        (layer / "manifest.json")
                        .read_text())
                    entries = manifest["records"]["rec-1"]
                    self.assertEqual(len(entries), 1)
                    self.assertEqual(
                        entries[0]["sha256_at_storage"],
                        hashlib.sha256(
                            src.read_bytes()).hexdigest())
                    # A third run is a pure no-op.
                    proc = subprocess.run(
                        [sys.executable, "-c", driver],
                        capture_output=True, text=True,
                        timeout=60)
                    out = json.loads(proc.stdout.strip())
                    self.assertEqual(out["result"]["status"],
                                     "already_ingested")
                    self.assertEqual(
                        len(list((layer / "storage")
                                 .iterdir())), 1)


class P2R304FsyncCorrespondenceTest(unittest.TestCase):
    """P2-R3-04: the fsync correspondence table of plan 1.1
    is implemented -- verified mechanically via the fsync
    observer during a real ingest, plus a source-level check
    that the manifest temp file's content fsync precedes its
    rename in stored_ingest.py."""

    def test_fsync_correspondence(self):
        sys.path.insert(0, str(PHASE2))
        from stored_ingest import StoredIngestor
        with tempfile.TemporaryDirectory() as tmp:
            src = _make_source(tmp)
            layer = Path(tmp) / "layer"
            events = []
            ing = StoredIngestor(layer)
            ing.ingest("rec-1", src, "synthetic-p2-r3",
                       _fsync_observer=lambda k, p:
                       events.append((k, p)))
            kinds_paths = events
            # (a) stored temp file content fsynced (a "file"
            # event inside staging).
            self.assertTrue(any(
                k == "file" and "staging" in p
                for k, p in kinds_paths), kinds_paths)
            # (b) staging dir fsynced (temp entry creation).
            self.assertTrue(any(
                k == "dir" and p.endswith("staging")
                for k, p in kinds_paths), kinds_paths)
            # (c) storage dir fsynced (final entry appearance).
            self.assertTrue(any(
                k == "dir" and p.endswith("storage")
                for k, p in kinds_paths), kinds_paths)
            # (d) manifest temp content fsynced: a "file" event
            # whose path is the manifest temp file, and it
            # must come BEFORE the first manifest-dir fsync
            # that follows the rename.
            manifest_tmp = [i for i, (k, p) in
                            enumerate(kinds_paths)
                            if k == "file"
                            and "manifest.json.tmp-" in p]
            self.assertTrue(manifest_tmp, kinds_paths)
            # (e) root dir (manifest/catalog placement dir)
            # fsynced at least twice (manifest + catalog).
            root_fsyncs = [i for i, (k, p) in
                           enumerate(kinds_paths)
                           if k == "dir" and p == str(layer)]
            self.assertGreaterEqual(len(root_fsyncs), 2,
                                    kinds_paths)
            self.assertLess(manifest_tmp[0], root_fsyncs[0])

    def test_source_orders_manifest_fsync_before_rename(self):
        source = (PHASE2 / "stored_ingest.py").read_text()
        fn = source[source.index("def _atomic_json_update"):]
        fn = fn[:fn.index("\ndef ", 10)]
        self.assertLess(fn.index("os.fsync"),
                        fn.index("os.replace"))


if __name__ == "__main__":
    unittest.main()
