"""F033-01 regression tests (design-review, section 3-4).

Coverage of the mandatory implementation requirements:
  R1  retained-memory definition corrected -> RetainedMemory-
      AccountingTest (the account covers chunk buffers, the
      joined body, bytes-like parse results, result-held bodies)
  R2  cumulative vs retained separated -> BatchBudgetTest uses
      the (B) cumulative budget while RetainedMemoryAccounting-
      Test exercises the (A) retained cap; the two constants are
      distinct objects with distinct semantics
  R3  body-join peak accounted -> test_body_mode_peak_counts_
      chunks_plus_joined_body (peak == 2x body size)
  R4  streaming hash implemented -> exercised by every test here;
      hash of a multi-chunk file equals the one-shot hash
  R5  64 MiB boundary -> PerFileCapBoundaryTest (exactly at cap
      OK, cap+1 refused before any byte is read, at the override
      scale AND at the real 67,108,864 default)
  R6  mid-read growth -> GrowthDuringReadTest (grew -> retry ->
      stable-over UNAVAILABLE / grew again UNAVAILABLE with the
      grew_past_cap detail / shrunk-stable OK / unstable STALE)
  R7  batch interruption + incompleteness -> BatchBudgetTest
  R8  legacy API compatibility -> LegacyCallerRegressionTest
      (plus the full pre-existing suite staying green)
  R9  hash-only mode never returns body -> HashOnlyApiTest
      (the HashRead TYPE has no body field at all)
  R10 hash input == parse input -> HashParseIdentityTest
  F-RT-3 (pre-submission red-team gate, post-F033 fix) ->
      BatchRetainedCapTest: read_batch body mode shares ONE
      retained account across the whole batch when the caller
      supplies none, so the (A) cap binds the bodies the batch
      holds simultaneously; the gate's 5 x 60 MiB repro is
      captured at full scale.

All data is synthetic. Large files are zeros / repeated blocks
written under a temporary directory.
"""
import dataclasses
import hashlib
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path

import fixtures as fx  # noqa: F401
import read_consistency as rc
from read_consistency import (ConsistentRead, HashRead,
                              RetainedMemoryAccount,
                              check_partial_applicability,
                              create_in_place_parent_revision,
                              read_batch, read_consistent,
                              read_hash)

MIB = 1 << 20


def _write(path, data):
    path.write_bytes(data)
    return path


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)


# ---------------------------------------------------------------- R5 --

class PerFileCapBoundaryTest(_Base):
    CAP = 4096

    def test_ruled_constants(self):
        self.assertEqual(rc.MAX_FILE_BYTES, 67108864)
        self.assertEqual(rc.RETAINED_MEMORY_CAP_BYTES, 268435456)
        # (A) and (B) are different control values (R2).
        self.assertNotEqual(rc.RETAINED_MEMORY_CAP_BYTES,
                            rc.BATCH_CUMULATIVE_BUDGET_BYTES_PROVISIONAL)

    def test_exactly_at_cap_is_ok_both_modes(self):
        payload = b"a" * self.CAP
        path = _write(self.dir / "at-cap.bin", payload)
        body = read_consistent(path, per_file_cap_bytes=self.CAP)
        self.assertEqual(body.status, "OK")
        self.assertEqual(body.data, payload)
        self.assertEqual(body.bytes_read, self.CAP)
        h = read_hash(path, per_file_cap_bytes=self.CAP)
        self.assertEqual(h.status, "OK")
        self.assertEqual(h.sha256,
                         hashlib.sha256(payload).hexdigest())
        self.assertEqual(h.size, self.CAP)

    def test_one_byte_over_refused_before_any_read(self):
        path = _write(self.dir / "over.bin", b"a" * (self.CAP + 1))
        for result in (
                read_consistent(path, per_file_cap_bytes=self.CAP),
                read_hash(path, per_file_cap_bytes=self.CAP)):
            self.assertEqual(result.status, "UNAVAILABLE")
            self.assertEqual(result.attempts, 1)   # no retry
            self.assertEqual(result.bytes_read, 0)  # nothing read
            self.assertEqual(
                result.detail,
                "over_limit: file_size=%d per_file_cap=%d"
                % (self.CAP + 1, self.CAP))
            self.assertIsNone(result.sha256)

    def test_over_cap_never_returns_body_hash_or_parse(self):
        path = _write(self.dir / "over2.bin", b"a" * (self.CAP + 1))
        parse_calls = []
        result = read_consistent(
            path, parse=lambda b: parse_calls.append(b),
            per_file_cap_bytes=self.CAP)
        self.assertEqual(result.status, "UNAVAILABLE")
        self.assertIsNone(result.data)
        self.assertIsNone(result.sha256)
        self.assertIsNone(result.parsed)
        self.assertEqual(parse_calls, [])  # parse never invoked

    def test_real_default_cap_boundary(self):
        # Exactly 64 MiB of zeros: hash-only read is OK and the
        # streaming hash equals the one-shot hash of the content.
        path = self.dir / "exact-64m.bin"
        block = b"\0" * MIB
        hasher = hashlib.sha256()
        with open(path, "wb") as fh:
            for _ in range(64):
                fh.write(block)
                hasher.update(block)
        result = read_hash(path)
        self.assertEqual(result.status, "OK")
        self.assertEqual(result.size, 67108864)
        self.assertEqual(result.sha256, hasher.hexdigest())
        # 64 MiB + 1 (sparse extension): refused by the pre-read
        # fstat at the REAL default cap, zero bytes read.
        over = self.dir / "over-64m.bin"
        with open(over, "wb") as fh:
            fh.truncate(67108865)
        refused = read_hash(over)
        self.assertEqual(refused.status, "UNAVAILABLE")
        self.assertEqual(refused.attempts, 1)
        self.assertEqual(refused.bytes_read, 0)
        self.assertEqual(
            refused.detail,
            "over_limit: file_size=67108865 per_file_cap=67108864")


# ---------------------------------------------------------------- R6 --

class GrowthDuringReadTest(_Base):
    CAP = 4 * MIB

    def _file(self, name, mib, byte=b"a"):
        path = self.dir / name
        with open(path, "wb") as fh:
            for _ in range(mib):
                fh.write(byte * MIB)
        return path

    def _append(self, path, mib, byte=b"a"):
        with open(path, "ab") as fh:
            for _ in range(mib):
                fh.write(byte * MIB)

    def test_grew_then_retry_finds_stable_over_cap(self):
        path = self._file("grow.bin", 3)
        state = {"appended": False}

        def hook(total):
            if total == MIB and not state["appended"]:
                state["appended"] = True
                self._append(path, 2)

        result = read_consistent(path, per_file_cap_bytes=self.CAP,
                                 _after_chunk_hook=hook)
        # Attempt 1 grew past the cap and aborted; the retry's
        # pre-read fstat found the file stably over the cap.
        self.assertEqual(result.status, "UNAVAILABLE")
        self.assertEqual(result.attempts, 2)
        self.assertEqual(
            result.detail,
            "over_limit: file_size=%d per_file_cap=%d"
            % (5 * MIB, self.CAP))
        self.assertIsNone(result.data)
        self.assertIsNone(result.sha256)

    def test_grew_on_both_attempts_is_unavailable_grew(self):
        path = self._file("grow2.bin", 3)
        state = {"appends": 0, "restores": 0}

        def hook(total):
            if total == MIB and state["appends"] < 2:
                state["appends"] += 1
                self._append(path, 2)
            elif total == 5 * MIB and state["restores"] < 1:
                # Undo attempt 1's growth BEFORE its retry, so
                # attempt 2 also starts within the cap and must
                # grow past it again on its own.
                state["restores"] += 1
                os.truncate(path, 3 * MIB)

        result = read_consistent(path, per_file_cap_bytes=self.CAP,
                                 _after_chunk_hook=hook)
        self.assertEqual(result.status, "UNAVAILABLE")
        self.assertEqual(result.attempts, 2)
        self.assertEqual(
            result.detail,
            "over_limit: grew_past_cap bytes_read=%d "
            "per_file_cap=%d" % (5 * MIB, self.CAP))
        self.assertIsNone(result.data)

    def test_grew_then_shrunk_stable_is_ok_on_retry(self):
        path = self._file("grow3.bin", 3)
        payload = b"final-stable-body"
        state = {"appended": False, "shrunk": False}

        def hook(total):
            if total == MIB and not state["appended"]:
                state["appended"] = True
                self._append(path, 2)
            elif total == 4 * MIB and not state["shrunk"]:
                state["shrunk"] = True
                path.write_bytes(payload)

        result = read_consistent(path, per_file_cap_bytes=self.CAP,
                                 _after_chunk_hook=hook)
        self.assertEqual(result.status, "OK")
        self.assertEqual(result.attempts, 2)
        self.assertEqual(result.data, payload)
        self.assertEqual(result.sha256,
                         hashlib.sha256(payload).hexdigest())

    def test_grew_then_unstable_is_stale(self):
        path = self._file("grow4.bin", 3)
        state = {"appended": False, "restored": False}

        def chunk_hook(total):
            if total == MIB and not state["appended"]:
                state["appended"] = True
                self._append(path, 2)
            elif total == 5 * MIB and not state["restored"]:
                state["restored"] = True
                os.truncate(path, 2 * MIB)

        def between_hook():
            path.write_bytes(b"c" * (2 * MIB) + b"!")

        result = read_consistent(
            path, per_file_cap_bytes=self.CAP,
            between_reads_hook=between_hook,
            _after_chunk_hook=chunk_hook)
        # Attempt 1 grew past the cap (retry per rule 3); attempt
        # 2 was within the cap but changed during the read, so the
        # outcome is STALE, not UNAVAILABLE.
        self.assertEqual(result.status, "STALE")
        self.assertEqual(result.attempts, 2)
        self.assertIsNone(result.data)
        self.assertIsNone(result.sha256)


# ------------------------------------------------------- R1 / R2 / R3 --

class RetainedMemoryAccountingTest(_Base):

    def test_body_mode_peak_counts_chunks_plus_joined_body(self):
        payload = b"x" * 100_000
        path = _write(self.dir / "peak.bin", payload)
        account = RetainedMemoryAccount()
        seen = {}

        def parse(data):
            seen["during_parse"] = account.current
            return {"len": len(data)}

        result = read_consistent(path, parse=parse,
                                 retained_account=account)
        self.assertEqual(result.status, "OK")
        # R3: during parse, chunk buffers AND the joined body are
        # both reserved -> the peak is twice the body size.
        self.assertEqual(seen["during_parse"], 200_000)
        self.assertEqual(account.peak, 200_000)
        # The result itself holds the body's reservation until
        # released; the chunk reservations are gone.
        self.assertEqual(account.current, 100_000)
        result.release()
        self.assertEqual(account.current, 0)
        result.release()  # idempotent
        self.assertEqual(account.current, 0)

    def test_hash_mode_retains_only_one_transient_chunk(self):
        path = self.dir / "hashonly.bin"
        with open(path, "wb") as fh:
            for _ in range(3):
                fh.write(b"y" * MIB)
        account = RetainedMemoryAccount()
        result = read_hash(path, retained_account=account)
        self.assertEqual(result.status, "OK")
        self.assertEqual(account.current, 0)
        self.assertEqual(account.peak, MIB)

    def test_retained_cap_refusal_at_join(self):
        path = _write(self.dir / "small.bin", b"z" * 64)
        account = RetainedMemoryAccount(cap_bytes=100)
        result = read_consistent(path, retained_account=account)
        # Chunks (64) fit; the join needs another 64 -> 128 > 100.
        self.assertEqual(result.status, "UNAVAILABLE")
        self.assertTrue(result.detail.startswith(
            "over_limit: retained_cap_exceeded"))
        self.assertIsNone(result.data)
        self.assertEqual(account.current, 0)  # nothing leaked

    def test_concurrent_reads_share_the_account(self):
        payload = b"q" * 64
        path = _write(self.dir / "conc.bin", payload)
        # Room for ONE body's peak (chunks 64 + joined 64).
        account = RetainedMemoryAccount(cap_bytes=128)
        a_started = threading.Event()
        b_done = threading.Event()
        outcome = {}

        def a_hook():
            a_started.set()
            outcome["a_waited"] = b_done.wait(timeout=30)

        def run_a():
            outcome["a"] = read_consistent(
                path, between_reads_hook=a_hook,
                retained_account=account)

        thread = threading.Thread(target=run_a)
        thread.start()
        self.assertTrue(a_started.wait(timeout=30))
        # A holds its 64 chunk bytes inside the read. B can take
        # 64 chunk bytes (128 total) but its join needs 64 more.
        b = read_consistent(path, retained_account=account)
        b_done.set()
        thread.join(timeout=30)
        self.assertEqual(b.status, "UNAVAILABLE")
        self.assertTrue(b.detail.startswith(
            "over_limit: retained_cap_exceeded"))
        a = outcome["a"]
        self.assertEqual(a.status, "OK")
        self.assertEqual(a.data, payload)
        a.release()
        self.assertEqual(account.current, 0)

    def test_result_context_manager_releases(self):
        payload = b"m" * 50
        path = _write(self.dir / "ctx.bin", payload)
        account = RetainedMemoryAccount()
        with read_consistent(path, retained_account=account) as r:
            self.assertEqual(r.status, "OK")
            self.assertEqual(account.current, 50)
        self.assertEqual(account.current, 0)


# ---------------------------------------------------------------- R7 --

class BatchBudgetTest(_Base):

    def _files(self, n, size=100):
        paths = []
        for i in range(n):
            paths.append(_write(self.dir / ("f%d.txt" % i),
                                bytes([65 + i]) * size))
        return paths

    def test_budget_stop_marks_batch_incomplete_independently(self):
        # CONTRACT CHANGE (design-review section 5): the
        # budget is a hard cumulative LIMIT -- the batch stops
        # BEFORE reading a file whose size exceeds the
        # remaining budget. Old expectations (pre-F057,
        # read-then-stop): bytes_read_total=300, files 1-3 OK,
        # boundary at paths[3], unscanned=[paths[4]]. New: with
        # 100-byte files and budget 250, files 1-2 are read
        # (200 bytes), file 3 (100 bytes > 50 remaining) is the
        # unread boundary, files 4-5 are unscanned, and the
        # cumulative I/O (200) never exceeds the budget (250).
        paths = self._files(5)
        batch = read_batch(paths, batch_budget_bytes=250)
        self.assertFalse(batch.complete)
        self.assertEqual(batch.bytes_read_total, 200)
        self.assertLessEqual(batch.bytes_read_total, 250)
        self.assertEqual(
            batch.stopped_reason,
            "over_limit: batch_budget_exhausted bytes_read=200 "
            "batch_budget=250")
        for p in paths[:2]:
            self.assertEqual(batch.status_for(p), "OK")
        # The boundary file was NOT read (attempts=0) but carries
        # the UNAVAILABLE budget entry...
        boundary = batch.results[str(paths[2])]
        self.assertEqual(boundary.status, "UNAVAILABLE")
        self.assertEqual(boundary.attempts, 0)
        self.assertEqual(boundary.bytes_read, 0)
        self.assertEqual(boundary.detail, batch.stopped_reason)
        # ...and the files after it were never attempted at all:
        # no result entries, recorded UNSCANNED, never verified.
        for p in paths[3:]:
            self.assertNotIn(str(p), batch.results)
            self.assertEqual(batch.status_for(p), "UNSCANNED")
        self.assertEqual(batch.unscanned,
                         [str(p) for p in paths[3:]])

    def test_batch_within_budget_is_complete(self):
        paths = self._files(3)
        batch = read_batch(paths)  # default: provisional budget
        self.assertTrue(batch.complete)
        self.assertEqual(batch.unscanned, [])
        self.assertEqual(batch.bytes_read_total, 300)
        self.assertEqual(
            batch.budget_bytes,
            rc.BATCH_CUMULATIVE_BUDGET_BYTES_PROVISIONAL)
        self.assertEqual(batch.stopped_reason, "")

    def test_batch_body_mode_boundary_entry_is_bodyless(self):
        # CONTRACT CHANGE (design-review section 5,
        # same ruling as the hash-mode test above): the
        # boundary moves one file earlier. Old expectations:
        # bytes_read_total=200, boundary at paths[2],
        # unscanned=[]. New: file 1 read (100 bytes), file 2
        # (100 bytes > 50 remaining) is the unread bodyless
        # boundary, file 3 is unscanned.
        paths = self._files(3)
        batch = read_batch(paths, mode="body", batch_budget_bytes=150)
        self.assertFalse(batch.complete)
        self.assertEqual(batch.bytes_read_total, 100)
        boundary = batch.results[str(paths[1])]
        self.assertIsInstance(boundary, ConsistentRead)
        self.assertEqual(boundary.status, "UNAVAILABLE")
        self.assertIsNone(boundary.data)
        self.assertEqual(boundary.attempts, 0)
        self.assertEqual(batch.unscanned, [str(paths[2])])


# ---------------------------------------------------------------- R9 --

class HashOnlyApiTest(_Base):

    def test_hashread_type_has_no_body_field_at_all(self):
        names = [f.name for f in dataclasses.fields(HashRead)]
        # CONTRACT CHANGE (design-review, F057-01): the
        # field list gains "total_bytes_read" (the cumulative
        # all-attempts I/O count her F057-01 mandates on every
        # read result). Old list: ["status", "sha256", "size",
        # "bytes_read", "attempts", "detail",
        # "read_completed_at"]. The R9 guarantee this test
        # exists for is unchanged: the new field is a count,
        # and no body-carrying field exists (see the forbidden
        # names asserted below).
        self.assertEqual(names, ["status", "sha256", "size",
                                 "bytes_read", "total_bytes_read",
                                 "attempts", "detail",
                                 "read_completed_at"])
        for forbidden in ("data", "parsed", "body"):
            self.assertNotIn(forbidden, names)

    def test_read_hash_result_carries_no_body(self):
        payload = b"hash only, please"
        path = _write(self.dir / "h.txt", payload)
        result = read_hash(path)
        self.assertEqual(result.status, "OK")
        self.assertFalse(hasattr(result, "data"))
        self.assertFalse(hasattr(result, "parsed"))
        self.assertNotIsInstance(result, ConsistentRead)
        self.assertEqual(result.sha256,
                         hashlib.sha256(payload).hexdigest())
        self.assertEqual(result.size, len(payload))
        self.assertIsNotNone(result.read_completed_at)

    def test_create_parent_revision_uses_hash_only_result(self):
        payload = b"parent body, stable"
        path = _write(self.dir / "parent.txt", payload)
        revision, result = create_in_place_parent_revision(path)
        self.assertIsInstance(result, HashRead)
        self.assertEqual(result.status, "OK")
        self.assertEqual(revision["form"], "in_place")
        self.assertEqual(revision["sha256"],
                         hashlib.sha256(payload).hexdigest())
        self.assertEqual(revision["checked_at"],
                         result.read_completed_at)


# --------------------------------------------------------------- R10 --

class HashParseIdentityTest(_Base):

    def test_parse_input_is_exactly_the_hashed_bytes(self):
        payload = json.dumps({"synthetic": True, "n": 42}).encode()
        path = _write(self.dir / "doc.json", payload)
        seen = {}

        def parse(data):
            seen["input"] = data
            return json.loads(data)

        result = read_consistent(path, parse=parse)
        self.assertEqual(result.status, "OK")
        self.assertEqual(seen["input"], payload)
        self.assertEqual(result.data, seen["input"])
        self.assertEqual(hashlib.sha256(seen["input"]).hexdigest(),
                         result.sha256)
        # ...and the hash-only mode agrees on the same bytes.
        self.assertEqual(read_hash(path).sha256, result.sha256)

    def test_parse_input_matches_final_attempt_after_change(self):
        path = _write(self.dir / "chg.txt", b"version-one")
        calls = {"n": 0}

        def mutate_once():
            calls["n"] += 1
            if calls["n"] == 1:
                path.write_bytes(b"version-two-is-longer")

        seen = {}

        def parse(data):
            seen["input"] = data
            return len(data)

        result = read_consistent(path, parse=parse,
                                 between_reads_hook=mutate_once)
        self.assertEqual(result.status, "OK")
        self.assertEqual(result.attempts, 2)
        self.assertEqual(seen["input"], b"version-two-is-longer")
        self.assertEqual(hashlib.sha256(seen["input"]).hexdigest(),
                         result.sha256)


# ---------------------------------------------------------------- R8 --

class LegacyCallerRegressionTest(_Base):

    def test_check_partial_applicability_contract_unchanged(self):
        payload = b"parent body v1"
        path = _write(self.dir / "body.txt", payload)
        ok = check_partial_applicability(
            path, hashlib.sha256(payload).hexdigest())
        self.assertEqual(ok.status, "OK")
        self.assertEqual(ok.data, payload)  # body-mode contract
        stale = check_partial_applicability(path, "0" * 64)
        self.assertEqual(stale.status, "STALE")
        self.assertIsNone(stale.data)
        missing = check_partial_applicability(
            self.dir / "nope.txt", "0" * 64)
        self.assertEqual(missing.status, "UNAVAILABLE")

    def test_create_parent_revision_with_parse_uses_body_mode(self):
        payload = json.dumps({"k": 1}).encode()
        path = _write(self.dir / "doc.json", payload)
        revision, result = create_in_place_parent_revision(
            path, parse=json.loads)
        self.assertIsInstance(result, ConsistentRead)
        self.assertEqual(result.parsed, {"k": 1})
        self.assertEqual(revision["sha256"],
                         hashlib.sha256(payload).hexdigest())
        self.assertEqual(revision["checked_at"],
                         result.read_completed_at)

    def test_expected_identity_still_binds_both_modes(self):
        payload = b"bound body"
        path = _write(self.dir / "bound.txt", payload)
        st = os.stat(path)
        identity = (st.st_dev, st.st_ino)
        other = _write(self.dir / "other.txt", b"unrelated")
        ost = os.stat(other)
        wrong = (ost.st_dev, ost.st_ino)
        self.assertEqual(
            read_consistent(path, expected_identity=identity).status,
            "OK")
        self.assertEqual(
            read_hash(path, expected_identity=identity).status, "OK")
        self.assertEqual(
            read_consistent(path, expected_identity=wrong).status,
            "STALE")
        self.assertEqual(
            read_hash(path, expected_identity=wrong).status, "STALE")

    def test_missing_and_non_regular_still_unavailable(self):
        for result in (read_consistent(self.dir / "gone.txt"),
                       read_hash(self.dir / "gone.txt")):
            self.assertEqual(result.status, "UNAVAILABLE")
        fifo = self.dir / "fifo"
        os.mkfifo(fifo)
        # O_NONBLOCK open + S_ISREG refusal: returns, never blocks.
        self.assertEqual(read_consistent(fifo).status, "UNAVAILABLE")
        self.assertEqual(read_hash(fifo).status, "UNAVAILABLE")


# ------------------------------------------------------------- F-RT-3 --

class BatchRetainedCapTest(_Base):
    """Gate finding F-RT-3 (rt_scratch/f033/red_team_report_
    f033_gate.md): read_batch(mode="body") with
    retained_account=None used to give every read a private
    per-call account, so the (A) retained cap bound each read
    in isolation and never the bodies the batch result holds
    simultaneously. The gate measured 5 x 60 MiB body-mode
    reads all OK, 314,572,800 bytes held at once (~117% of
    the 268,435,456 cap), zero refusals, complete=True.
    Post-fix, one shared account binds the whole batch: a
    retained refusal stops the batch with the same
    incompleteness marking as the (B) budget stop."""

    SIZE = 60 * MIB

    def _big_files(self, n):
        paths = []
        block = b"\0" * MIB
        for i in range(n):
            p = self.dir / ("big%d.bin" % i)
            with open(p, "wb") as f:
                for _ in range(self.SIZE // MIB):
                    f.write(block)
            paths.append(p)
        return paths

    @staticmethod
    def _held(batch):
        return sum(len(r.data) for r in batch.results.values()
                   if r.status == "OK")

    def _assert_cap_stop(self, batch, paths):
        """The shared shape of a retained-cap batch stop:
        some bodies held, all within the cap; one retained
        refusal recorded; the batch marked incomplete with
        the refusal as stopped_reason; every later file
        unscanned and without a result entry."""
        held = self._held(batch)
        self.assertGreater(held, 0)
        self.assertLessEqual(held, rc.RETAINED_MEMORY_CAP_BYTES)
        statuses = [batch.status_for(p) for p in paths]
        self.assertIn("UNAVAILABLE", statuses)
        refused_at = statuses.index("UNAVAILABLE")
        refused = batch.results[str(paths[refused_at])]
        self.assertTrue(refused.detail.startswith(
            "over_limit: retained_cap_exceeded"))
        self.assertIsNone(refused.data)
        self.assertFalse(batch.complete)
        self.assertEqual(batch.stopped_reason, refused.detail)
        for p in paths[refused_at + 1:]:
            self.assertEqual(batch.status_for(p), "UNSCANNED")
            self.assertNotIn(str(p), batch.results)
        self.assertEqual(batch.unscanned,
                         [str(p) for p in paths[refused_at + 1:]])

    # CALL CHANGE (design-review section 5): the two
    # default-account tests below now pass an explicit
    # batch_budget_bytes of 1 GiB. Reason: these tests' subject
    # is the (A) RETAINED cap binding a whole batch (F-RT-3);
    # they were written when the default (B) budget was the
    # 1 GiB provisional placeholder. The review R57 ruling DECIDED
    # the default budget at 128 MiB, under which the (B)
    # budget -- correctly -- stops a 5 x 60 MiB batch before
    # the retained cap is ever reached. The explicit budget
    # restores the tests' original isolation (budget not the
    # binding constraint); every assertion is unchanged.

    def test_gate_repro_default_account_enforces_cap_across_batch(self):
        # The gate's exact repro at full scale: 5 x 60 MiB
        # body-mode reads, retained_account=None. Pre-fix this
        # returned 5/5 OK with 314,572,800 bytes held at once
        # and complete=True.
        paths = self._big_files(5)
        batch = read_batch(paths, mode="body",
                           batch_budget_bytes=1 << 30)
        self.assertNotEqual(
            [batch.status_for(p) for p in paths], ["OK"] * 5)
        self._assert_cap_stop(batch, paths)

    def test_default_account_stop_leaves_later_files_unscanned(self):
        paths = self._big_files(6)
        batch = read_batch(paths, mode="body",
                           batch_budget_bytes=1 << 30)
        self._assert_cap_stop(batch, paths)
        # At least one file after the refusal was never
        # attempted (the refusal is not the last file).
        self.assertTrue(batch.unscanned)

    def test_caller_supplied_account_is_the_one_enforced(self):
        # Contract pin (already true pre-fix): a supplied
        # account is the shared account the batch enforces,
        # and its balance afterwards is exactly the bodies the
        # batch still holds.
        account = RetainedMemoryAccount(cap_bytes=128 * MIB)
        paths = self._big_files(3)
        batch = read_batch(paths, mode="body",
                           retained_account=account)
        self.assertFalse(batch.complete)
        held = self._held(batch)
        self.assertGreater(held, 0)
        self.assertLessEqual(held, 128 * MIB)
        self.assertLessEqual(account.peak, 128 * MIB)
        self.assertEqual(account.current, held)
        refused = [r for r in batch.results.values()
                   if r.status == "UNAVAILABLE"]
        self.assertEqual(len(refused), 1)
        self.assertTrue(refused[0].detail.startswith(
            "over_limit: retained_cap_exceeded"))


if __name__ == "__main__":
    unittest.main()
