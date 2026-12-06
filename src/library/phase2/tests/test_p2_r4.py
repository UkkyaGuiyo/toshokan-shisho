"""P2-R4-01..06: allowed-root validation -> read_consistent
identity binding on the ACTUAL call path (plan section 2.1;
supplement 5.3, R017-04). The validation under test is
phase2/path_validation.validate_and_read, which resolves
the real path, captures (st_dev, st_ino), and passes it as
expected_identity into Phase 1's read_consistent.
"""
import hashlib
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from path_validation import (  # noqa: E402
    PathRefusedError, validate_allowed_path, validate_and_read)


class P2R4Test(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.root = tmp / "allowed"
        self.root.mkdir()
        self.outside = tmp / "outside"
        self.outside.mkdir()
        self.inside_file = self.root / "doc.txt"
        self.inside_file.write_bytes(b"INSIDE BODY\n" * 100)
        self.outside_file = self.outside / "secret.txt"
        self.outside_file.write_bytes(b"OUTSIDE BODY\n" * 100)

    def tearDown(self):
        self._tmp.cleanup()

    def test_r4_01_normal_file(self):
        validation, result = validate_and_read(
            self.inside_file, [self.root])
        self.assertEqual(result.status, "OK")
        self.assertEqual(
            result.sha256,
            hashlib.sha256(
                self.inside_file.read_bytes()).hexdigest())
        self.assertEqual(result.data,
                         self.inside_file.read_bytes())
        self.assertEqual(validation["real_path"],
                         os.path.realpath(self.inside_file))

    def test_r4_02_symlink_outside_refused(self):
        link = self.root / "escape.txt"
        link.symlink_to(self.outside_file)
        with self.assertRaises(PathRefusedError):
            validate_allowed_path(link, [self.root])
        with self.assertRaises(PathRefusedError):
            validate_and_read(link, [self.root])

    def test_r4_03_swap_after_validation_before_open(self):
        target = self.root / "target.txt"
        target.write_bytes(b"VALIDATED BODY\n" * 100)
        link = self.root / "link.txt"
        link.symlink_to(target)

        def swap():
            link.unlink()
            link.symlink_to(self.outside_file)

        validation, result = validate_and_read(
            link, [self.root], _after_validation_hook=swap)
        # The opened file's identity differs from the
        # validated one: refused before the outside body is
        # consumed; never recorded as confirmed.
        self.assertNotEqual(result.status, "OK")
        self.assertEqual(result.status, "STALE")
        self.assertIsNone(result.data)
        self.assertIsNone(result.sha256)

    def test_r4_04_swap_during_read(self):
        target = self.root / "target.txt"
        target.write_bytes(b"FIRST BODY\n" * 100)
        other = self.root / "other.txt"
        other.write_bytes(b"SECOND BODY\n" * 100)
        link = self.root / "link.txt"
        link.symlink_to(target)

        def swap():
            link.unlink()
            link.symlink_to(other)

        validation, result = validate_and_read(
            link, [self.root], _between_reads_hook=swap)
        self.assertEqual(result.status, "STALE")
        self.assertIsNone(result.data)

    def test_r4_05_fifo_refused_without_blocking(self):
        fifo = self.root / "pipe"
        os.mkfifo(fifo)
        start = time.monotonic()
        validation, result = validate_and_read(fifo,
                                               [self.root])
        elapsed = time.monotonic() - start
        self.assertEqual(result.status, "UNAVAILABLE")
        self.assertLess(elapsed, 5.0)
        self.assertIsNone(result.data)

    def test_r4_06_rename_replacement_during_read(self):
        target = self.root / "doc.txt"
        target.write_bytes(b"OLD BODY\n" * 100)
        replacement = self.root / "replacement.tmp"
        replacement.write_bytes(b"NEW BODY\n" * 100)

        def swap():
            os.replace(replacement, target)

        validation, result = validate_and_read(
            target, [self.root], _between_reads_hook=swap)
        # The old body must not be returned as the current
        # body: the read is invalidated -> STALE, no payload.
        self.assertEqual(result.status, "STALE")
        self.assertIsNone(result.data)
        self.assertIsNone(result.sha256)


if __name__ == "__main__":
    unittest.main()
