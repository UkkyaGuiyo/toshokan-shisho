"""F057 regression tests (design-review, sections 3-5).

  F057-01  cumulative I/O accounting: total_bytes_read sums
           ALL attempts (first + retry), including chunks the
           retained cap refused and bytes read before a
           mid-read OSError; bytes_read keeps its final-attempt
           meaning; read_batch budgets on total_bytes_read.
           -> TotalBytesReadTest, BatchBudgetHardCapTest
  F057-02  reserve BEFORE allocating: chunk reads reserve the
           planned size before os.read() runs (proven by an
           os.read spy observing the account already holding
           the reservation at read time); the join reserves the
           planned joined size before joining.
           -> ReserveBeforeAllocateTest
  review R57 s5 the batch budget is DECIDED at 128 MiB and is a
           hard cumulative LIMIT: stop before a read the
           remaining budget cannot cover; chunk plans are
           clamped to the remaining allowance so cumulative
           I/O never exceeds the budget; her exact repro
           (2 files x 10 B, budget 15 B) must not complete.
           -> BatchBudgetHardCapTest
  OBS-1    (red-team gate on this round) the exact-fit
           boundary: a file whose size exactly equals the
           remaining budget was read in full yet recorded
           UNAVAILABLE, because the EOF probe met the
           exhausted allowance before its zero-byte read.
           The budget caps cumulative I/O; it does not
           require headroom. -> ExactFitBudgetTest

All data is synthetic.
"""
import hashlib
import os
import tempfile
import unittest
from pathlib import Path

import fixtures as fx  # noqa: F401
import read_consistency as rc
from read_consistency import (RetainedMemoryAccount, read_batch,
                              read_consistent, read_hash)

MIB = 1 << 20


def _write(path, data):
    path.write_bytes(data)
    return path


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)


# ------------------------------------------------------------ F057-01 --

class TotalBytesReadTest(_Base):

    def test_stable_read_total_equals_final_attempt(self):
        payload = b"stable body" * 10
        path = _write(self.dir / "s.txt", payload)
        for result in (read_consistent(path), read_hash(path)):
            self.assertEqual(result.status, "OK")
            self.assertEqual(result.bytes_read, len(payload))
            self.assertEqual(result.total_bytes_read, len(payload))

    def test_retry_attempts_are_all_counted(self):
        # Her F057-01 repro shape: the first attempt's bytes
        # used to vanish from the accounting when a retry
        # followed. A 10-byte file changed during attempt 1 is
        # read twice: bytes_read (final attempt) = 10,
        # total_bytes_read (all I/O) = 20.
        path = _write(self.dir / "chg.txt", b"0123456789")
        calls = {"n": 0}

        def mutate_once():
            calls["n"] += 1
            if calls["n"] == 1:
                path.write_bytes(b"0123456789")

        result = read_hash(path, between_reads_hook=mutate_once)
        self.assertEqual(result.status, "OK")
        self.assertEqual(result.attempts, 2)
        self.assertEqual(result.bytes_read, 10)
        self.assertEqual(result.total_bytes_read, 20)

    def test_growth_abort_bytes_are_counted(self):
        # Bytes read by an attempt that the growth monitor
        # aborts are real I/O: two growth attempts of a 3 MiB
        # file under a 4 MiB cap each read 5 MiB before the
        # abort (the F033 growth scenario); the total is the
        # sum over both attempts, not the final attempt alone.
        cap = 4 * MIB
        path = _write(self.dir / "grow.bin", b"g" * (3 * MIB))
        state = {"appends": 0, "restores": 0}

        def hook(total):
            if total == MIB and state["appends"] < 2:
                state["appends"] += 1
                with open(path, "ab") as f:
                    f.write(b"g" * (2 * MIB))
            elif total == 5 * MIB and state["restores"] < 1:
                state["restores"] += 1
                path.write_bytes(b"g" * (3 * MIB))

        result = read_consistent(path, per_file_cap_bytes=cap,
                                 _after_chunk_hook=hook)
        self.assertEqual(result.status, "UNAVAILABLE")
        self.assertTrue(result.detail.startswith(
            "over_limit: grew_past_cap"))
        self.assertEqual(result.bytes_read, 5 * MIB)
        self.assertEqual(result.total_bytes_read, 10 * MIB)

    def test_bytes_before_mid_read_oserror_are_counted(self):
        # A chunk read successfully and THEN an OSError: the
        # bytes already read belong to the cumulative total
        # even though the attempt produced no result.
        path = _write(self.dir / "big.bin", b"e" * (2 * MIB))
        calls = {"n": 0}

        def boom(total):
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("synthetic mid-read failure")

        result = read_hash(path, _after_chunk_hook=boom)
        self.assertEqual(result.status, "UNAVAILABLE")
        self.assertEqual(result.total_bytes_read, MIB)
        self.assertEqual(result.bytes_read, 0)

    def test_retained_refusal_reads_nothing_and_counts_nothing(self):
        # F057-01's second repro (20 B file, 10 B retained
        # cap) under the F057-02 reserve-first discipline: the
        # refusal now happens BEFORE the read, so no byte is
        # read and the honestly counted total is 0 -- the old
        # defect (20 bytes read, 0 reported) cannot recur,
        # because a refused chunk is never read at all.
        path = _write(self.dir / "r.txt", b"r" * 20)
        account = RetainedMemoryAccount(cap_bytes=10)
        result = read_consistent(path, retained_account=account)
        self.assertEqual(result.status, "UNAVAILABLE")
        self.assertTrue(result.detail.startswith(
            "over_limit: retained_cap_exceeded"))
        self.assertEqual(result.total_bytes_read, 0)
        self.assertEqual(account.current, 0)


# ------------------------------------------------------------ F057-02 --

class ReserveBeforeAllocateTest(_Base):

    def test_chunk_reservation_precedes_the_read(self):
        # Spy on os.read: at the moment each read runs, the
        # shared account must ALREADY hold that chunk's
        # reservation. Pre-F057 the acquire happened after the
        # read returned, so the spy observed 0.
        payload = b"z" * 100_000
        path = _write(self.dir / "spy.txt", payload)
        account = RetainedMemoryAccount()
        observed = []
        real_read = os.read

        def spy(fd, n):
            observed.append(account.current)
            return real_read(fd, n)

        os.read = spy
        try:
            result = read_consistent(path,
                                     retained_account=account)
        finally:
            os.read = real_read
        self.assertEqual(result.status, "OK")
        # First read: the full planned size (the file's size,
        # below one chunk) was already reserved.
        self.assertEqual(observed[0], len(payload))
        result.release()
        self.assertEqual(account.current, 0)

    def test_join_refusal_leaves_no_reservation_behind(self):
        # An account that can hold the chunks but not chunks +
        # joined body refuses at the join; afterwards nothing
        # leaks (current returns to 0).
        payload = b"j" * 100_000
        path = _write(self.dir / "j.txt", payload)
        account = RetainedMemoryAccount(
            cap_bytes=len(payload) + len(payload) // 2)
        result = read_consistent(path, retained_account=account)
        self.assertEqual(result.status, "UNAVAILABLE")
        self.assertTrue(result.detail.startswith(
            "over_limit: retained_cap_exceeded"))
        self.assertEqual(account.current, 0)
        self.assertEqual(result.total_bytes_read, len(payload))


# ------------------------------------------------- review R57 s5 hard cap --

class BatchBudgetHardCapTest(_Base):

    def _files(self, sizes, prefix="f"):
        paths = []
        for i, size in enumerate(sizes):
            paths.append(_write(self.dir / ("%s%d.bin" % (prefix, i)),
                                bytes([65 + i]) * size))
        return paths

    def test_decided_budget_value(self):
        self.assertEqual(rc.BATCH_CUMULATIVE_BUDGET_BYTES,
                         134_217_728)
        paths = self._files([10])
        batch = read_batch(paths)
        self.assertEqual(batch.budget_bytes, 134_217_728)
        self.assertTrue(batch.complete)

    def test_her_repro_two_files_budget_15(self):
        # Her exact F057-01 repro at batch level: 2 files of
        # 10 B under a 15 B budget used to read both files
        # fully and report complete=True. The hard cap stops
        # BEFORE the second file (10 remaining-needed > 5
        # remaining): cumulative I/O 10 <= 15, batch incomplete.
        paths = self._files([10, 10])
        batch = read_batch(paths, batch_budget_bytes=15)
        self.assertFalse(batch.complete)
        self.assertEqual(batch.bytes_read_total, 10)
        self.assertLessEqual(batch.bytes_read_total, 15)
        self.assertEqual(batch.status_for(paths[0]), "OK")
        boundary = batch.results[str(paths[1])]
        self.assertEqual(boundary.status, "UNAVAILABLE")
        self.assertEqual(boundary.attempts, 0)
        self.assertEqual(
            batch.stopped_reason,
            "over_limit: batch_budget_exhausted bytes_read=10 "
            "batch_budget=15")

    def test_allowance_clamps_a_single_read(self):
        # A read given a 30-byte I/O allowance over a 100-byte
        # file consumes exactly 30 bytes of I/O and refuses:
        # the budget binds at chunk granularity, not only
        # between files.
        path = _write(self.dir / "one.bin", b"a" * 100)
        result = read_hash(path, _io_budget=30)
        self.assertEqual(result.status, "UNAVAILABLE")
        self.assertTrue(result.detail.startswith(
            "over_limit: batch_budget_exceeded"))
        self.assertEqual(result.total_bytes_read, 30)

    def test_batch_total_counts_retries(self):
        # The batch sum is over total_bytes_read: a file whose
        # first attempt is discarded still consumed its I/O.
        # (Exercised through the per-file results the batch
        # returns; the mutating seam is not forwarded by
        # read_batch, so the retry accounting itself is pinned
        # by TotalBytesReadTest and the batch sum by this
        # stable-file identity: total == sum of totals.)
        paths = self._files([10, 20, 30])
        batch = read_batch(paths, batch_budget_bytes=1000)
        self.assertTrue(batch.complete)
        self.assertEqual(
            batch.bytes_read_total,
            sum(r.total_bytes_read for r in batch.results.values()))
        self.assertEqual(batch.bytes_read_total, 60)

    def test_unscanned_never_verified_under_hard_cap(self):
        paths = self._files([10, 10, 10])
        batch = read_batch(paths, batch_budget_bytes=15)
        self.assertFalse(batch.complete)
        self.assertEqual(batch.status_for(paths[2]), "UNSCANNED")
        self.assertNotIn(str(paths[2]), batch.results)


class ExactFitBudgetTest(_Base):
    """OBS-1 (red-team gate on the F057 round): the
    exact-fit boundary of the hard budget cap.

    Pre-fix, a file whose size EXACTLY equalled the
    remaining budget was read in full (cumulative I/O ==
    budget, no excess) yet recorded UNAVAILABLE
    (batch_budget_exceeded) with the batch incomplete: the
    EOF probe in _read_once hit the allowance check
    (io_remaining == 0) before its zero-byte read could
    prove EOF. The budget is a cap on cumulative I/O, not
    a requirement of headroom, so an exactly-fitting read
    must succeed. The fix proves EOF at that point by an
    fstat size comparison (no bytes consumed); the closing
    identity checks still guard the window after it.

    The four exact-fit tests fail pre-fix; the one-byte-
    under control passes on both versions by design -- it
    is a declared preservation control pinning that the
    hard cap still binds below the boundary."""

    def test_exact_fit_single_file_completes(self):
        path = _write(self.dir / "exact.bin", b"E" * 5000)
        batch = read_batch([path], batch_budget_bytes=5000)
        self.assertTrue(batch.complete)
        self.assertEqual(batch.bytes_read_total, 5000)
        self.assertLessEqual(batch.bytes_read_total, 5000)
        self.assertEqual(batch.status_for(path), "OK")

    def test_exact_fit_body_mode_completes(self):
        path = _write(self.dir / "exact.bin", b"E" * 5000)
        batch = read_batch([path], mode="body",
                           batch_budget_bytes=5000)
        self.assertTrue(batch.complete)
        self.assertEqual(batch.bytes_read_total, 5000)
        result = batch.results[str(path)]
        self.assertEqual(result.status, "OK")
        self.assertEqual(result.data, b"E" * 5000)

    def test_exact_fit_as_later_batch_file(self):
        # The boundary is about the REMAINING budget: a
        # later file that exactly consumes what is left
        # completes the batch.
        paths = [_write(self.dir / "f0.bin", b"E" * 5000),
                 _write(self.dir / "f1.bin", b"S" * 3000)]
        batch = read_batch(paths, batch_budget_bytes=8000)
        self.assertTrue(batch.complete)
        self.assertEqual(batch.bytes_read_total, 8000)
        for p in paths:
            self.assertEqual(batch.status_for(p), "OK")

    def test_direct_allowance_exact_fit(self):
        path = _write(self.dir / "exact.bin", b"E" * 5000)
        result = read_hash(path, _io_budget=5000)
        self.assertEqual(result.status, "OK")
        self.assertEqual(result.total_bytes_read, 5000)

    def test_one_byte_under_still_refuses(self):
        # Preservation control (passes pre- and post-fix):
        # one byte under the file size, the allowance still
        # stops the read mid-file and cumulative I/O stays
        # within the allowance.
        path = _write(self.dir / "exact.bin", b"E" * 5000)
        result = read_hash(path, _io_budget=4999)
        self.assertEqual(result.status, "UNAVAILABLE")
        self.assertTrue(result.detail.startswith(
            "over_limit: batch_budget_exceeded"))
        self.assertEqual(result.total_bytes_read, 4999)


if __name__ == "__main__":
    unittest.main()
