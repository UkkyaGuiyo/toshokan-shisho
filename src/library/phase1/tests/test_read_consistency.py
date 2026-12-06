"""D5 tests: read-consistency contract (same-fd read, fstat pair,
one retry, STALE / UNAVAILABLE)."""
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path

import fixtures as fx  # noqa: F401
from read_consistency import read_consistent


class ReadConsistencyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def _write(self, name, data):
        path = self.dir / name
        path.write_bytes(data)
        return path

    def test_stable_file_ok_hash_and_parse_from_same_bytes(self):
        payload = json.dumps({"synthetic": True, "n": 7}).encode()
        path = self._write("stable.json", payload)
        result = read_consistent(path, parse=json.loads)
        self.assertEqual(result.status, "OK")
        self.assertEqual(result.data, payload)
        self.assertEqual(result.sha256,
                         hashlib.sha256(payload).hexdigest())
        self.assertEqual(result.parsed, {"synthetic": True, "n": 7})
        self.assertEqual(result.attempts, 1)

    def test_change_during_read_retries_once_and_recovers(self):
        path = self._write("changing.txt", b"version-one")
        calls = {"n": 0}

        def mutate_once():
            calls["n"] += 1
            if calls["n"] == 1:
                path.write_bytes(b"version-two-is-longer")

        result = read_consistent(path, between_reads_hook=mutate_once)
        self.assertEqual(result.status, "OK")
        self.assertEqual(result.attempts, 2)
        self.assertEqual(result.data, b"version-two-is-longer")
        self.assertEqual(
            result.sha256,
            hashlib.sha256(b"version-two-is-longer").hexdigest())

    def test_persistent_change_is_stale_never_current(self):
        path = self._write("unstable.txt", b"seed")
        counter = {"n": 0}

        def mutate_always():
            counter["n"] += 1
            path.write_bytes(b"seed-%d-longer-and-longer" % counter["n"])

        result = read_consistent(path, between_reads_hook=mutate_always)
        self.assertEqual(result.status, "STALE")
        self.assertEqual(result.attempts, 2)
        self.assertIsNone(result.data)
        self.assertIsNone(result.sha256)

    def test_missing_file_is_unavailable_not_stale(self):
        result = read_consistent(self.dir / "does-not-exist.txt")
        self.assertEqual(result.status, "UNAVAILABLE")
        self.assertIsNone(result.data)

    def test_symlink_retarget_during_read_is_detected(self):
        target_a = self._write("a.txt", b"target-a")
        target_b = self._write("b.txt", b"target-b-is-different")
        link = self.dir / "link.txt"
        os.symlink(target_a, link)
        calls = {"n": 0}

        def retarget_once():
            calls["n"] += 1
            if calls["n"] == 1:
                link.unlink()
                os.symlink(target_b, link)

        result = read_consistent(link, between_reads_hook=retarget_once)
        # Attempt 1 sees the identity change; the retry reads the new
        # target consistently, or reports STALE -- but it must never
        # return target-a's bytes as if nothing happened.
        self.assertIn(result.status, ("OK", "STALE"))
        if result.status == "OK":
            self.assertEqual(result.data, b"target-b-is-different")
            self.assertEqual(result.attempts, 2)


if __name__ == "__main__":
    unittest.main()
