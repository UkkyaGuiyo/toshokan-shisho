"""D5: read-consistency contract (frozen design 3.3, R010-06).

design-review, decision D5 (ACCEPT_WITH_CONDITIONS):
  1. Open the target once; read from the same file descriptor.
  2. Compare fstat before and after the read.
  3. Compare size and mtime_ns, plus dev / inode / ctime_ns where
     available.
  4. Confirm the path's identity matches the opened descriptor.
  5. Parsing and SHA-256 are computed from the SAME read bytes --
     never fetch the body twice (once for hashing, once for use).
  6. On a detected change, retry the whole read exactly once.
  7. Still unstable -> STALE; unreadable -> UNAVAILABLE.

A metadata match is NOT a hash verification (her D5 note): this
function always computes the SHA-256 of the bytes it returns.

Result status values reuse the G2 search-state vocabulary:
OK / STALE / UNAVAILABLE.

F020-03 (design-review audit): an OK result now also carries
``read_completed_at`` -- a timezone-aware ISO 8601 timestamp taken
inside the SAME successful attempt that produced ``sha256``, at the
moment that attempt's closing identity checks passed. Callers
building an in_place parent_revision MUST take both values from one
result; ``create_in_place_parent_revision()`` below does exactly
that mechanically, instead of relying on callers to pair a hash from
one read with a timestamp from another.

R017-04 enforcement points implemented here (the rest of R017-04 is
Phase 2 test-plan material):
  * Non-regular files are refused: the target is opened with
    O_NONBLOCK (so a FIFO can never block the reader) and the opened
    descriptor must satisfy S_ISREG, otherwise UNAVAILABLE.
  * ``expected_identity=(st_dev, st_ino)`` binds a read to a file
    identity captured by an earlier allowed-path validation: the
    opened descriptor's identity is compared BEFORE any byte is
    read, so a symlink swapped in between validation and open is
    caught before the wrong body is consumed. A mismatch is a
    change-during-read (one retry, then STALE).

Caller contract (the external reviewer connection notes, design-review
audit, section 5 -- recorded here because they bind every caller):

  * read_consistent() deliberately does NOT compare the read hash
    against a partial record's parent_revision. The CALLER must do
    that comparison: if the current hash differs from the
    parent_revision hash pinned when the partial record was created,
    the partial record must NOT be applied to the current body --
    treat it as STALE (frozen design F013-02). The convenience
    wrapper check_partial_applicability() below performs exactly
    this comparison for callers that want it done in one place.
  * When an in_place partial record is created, its sha256 and
    checked_at must come from the SAME single read. Use
    create_in_place_parent_revision(): it takes both from one OK
    read result (the hash, and read_completed_at as checked_at) --
    never pair a hash from one read with a timestamp from another.
  * R017-04: read_consistent() opens whatever path it is given.
    Callers MUST run the allowed-path validation (real-path check
    against the permitted roots) BEFORE calling it; this module is
    not a path-policy enforcement point. Passing the identity from
    that validation as expected_identity closes the
    validation-to-open swap window mechanically.

====================================================================
F033-01 (design-review ruling): read-size caps, streaming
hash, and the two separated budgets. Implemented here; the design
re-submission was waived by the ruling (implementation + tests are
submitted together instead).

Per-file cap (F033-01-A, ACCEPT):
  * MAX_FILE_BYTES = 67,108,864 (64 MiB). The fstat taken right
    after open, BEFORE the first read, refuses a file whose
    st_size exceeds the cap: not one byte is read, no retry (the
    refusal is deterministic), status UNAVAILABLE, detail
    "over_limit: file_size=<N> per_file_cap=<M>".
  * Growth during the read is monitored by the cumulative byte
    counter: the moment the bytes actually read exceed the cap the
    attempt aborts, detail
    "over_limit: grew_past_cap bytes_read=<N> per_file_cap=<M>".
  * An over-limit attempt NEVER returns body, hash, or parse.

(A) Retained-memory cap (F033-01-B, ruling item A):
  * RETAINED_MEMORY_CAP_BYTES = 268,435,456 (256 MiB) is the cap
    on RETAINED memory, defined precisely as the sum, across all
    reads sharing one RetainedMemoryAccount, of the body buffers
    the read layer holds simultaneously:
      - chunk buffers accumulated by a body-mode read in progress;
      - the joined body produced from those chunks (at join time
        the chunks AND the joined body coexist, so a read of an
        N-byte body peaks at ~2N bytes of reservations, NOT N --
        F033-01-R3);
      - a bytes-like parse result, held alongside the body;
      - the body buffer of every OK body-mode result that has not
        been release()d yet (the reservation transfers to the
        result; callers using a shared account must release
        results they no longer need).
    Parse execution happens while the chunk buffers and the joined
    body are BOTH still reserved, so the read layer's reservations
    during the parse window are the maximal ones; allocations a
    parse function makes internally beyond a bytes-like return
    value are that function's own domain.
  * Hash-only reads retain nothing beyond one transient chunk
    buffer (<= CHUNK_BYTES), reserved and released per chunk.
  * SCOPE of the cap (F057-02, design-review): the
    256 MiB cap governs the MANAGED body buffers listed above
    -- the buffers THIS layer allocates and holds -- and
    nothing else. It is NOT a cap on process RSS: RSS also
    includes the interpreter/runtime, the hasher state, path
    and bookkeeping objects, and any other allocation outside
    this layer, none of which the account can see or bound.
    Parse-side allocation follows its own bounded contract,
    stated precisely: the account reserves a parse RESULT only
    when it is bytes-like (bytes / bytearray / memoryview);
    allocations a parse callable makes INTERNALLY (decoded
    structures such as the dict/list tree json.loads builds,
    intermediate strings, and its return value when it is not
    bytes-like) are NOT reserved by this account and are NOT
    bounded by RETAINED_MEMORY_CAP_BYTES. They are bounded
    only by the parse callable's own contract over its input,
    and that input is itself bounded (a body that passed the
    64 MiB per-file cap). A caller that needs a hard bound on
    parse-side memory must use a parse callable whose extra
    allocation is bounded by a stated function of its input
    size; this layer cannot control an arbitrary callable's
    internal allocations, and does not claim to.
  * If a reservation cannot be satisfied, the read refuses with
    UNAVAILABLE, detail
    "over_limit: retained_cap_exceeded retained=<N>
    retained_cap=<M>", no retry. A read that is not given an
    account uses a private per-call account with the standard
    cap, so the peak accounting (chunks + joined body) is enforced
    within every single body-mode read as well.
  * read_batch() is the batch path into this accounting: in
    body mode it creates ONE RetainedMemoryAccount shared by
    the whole batch when the caller supplies none (F-RT-3), so
    the cap binds the bodies the batch result holds
    simultaneously, not just each read in isolation. When a
    body-mode read in a batch is refused by the retained cap,
    the batch stops there: the refused file keeps its
    UNAVAILABLE entry, every later file is left UNSCANNED, and
    the batch records complete=False with stopped_reason set
    to the refusal detail -- the same incompleteness marking
    as the (B) budget stop below. Hash mode retains nothing
    beyond transient chunks and is unaffected.

(B) Batch cumulative-read budget (F033-01-B, ruling item B;
value DECIDED by design-review section 5):
  * A SEPARATE control value from (A): the cumulative number of
    bytes one batch scan (read_batch()) reads, regardless of how
    little is retained at any instant.
  * VALUE: 128 MiB = 134,217,728 bytes
    (BATCH_CUMULATIVE_BUDGET_BYTES), decided after the D6
    measurements (stored 15.20 MiB + in_place 0.56 MiB per full
    sweep of the 230-record corpus -> ~8.12x headroom; the
    provisional 1 GiB placeholder was not justified and is
    gone). OPEN_ISSUES item 45 is closed by this decision.
  * The budget is a hard cumulative LIMIT, not a stop guideline
    (review R57 section 5 condition): the accounting quantity is
    total_bytes_read (F057-01: EVERY attempt counts -- first
    attempt + retry, chunks later refused by the retained cap,
    and bytes read before a mid-read OSError). read_batch()
    stops BEFORE reading a file whose size exceeds the
    remaining budget, and caps each read at the remaining
    budget at chunk granularity, so a batch's cumulative I/O
    can never exceed the budget. The file at the stop point
    receives an UNAVAILABLE entry (attempts=0 when it was never
    read, detail "over_limit: batch_budget_exhausted
    bytes_read=<N> batch_budget=<M>"; a read aborted mid-file
    by the budget keeps its own entry with detail
    "over_limit: batch_budget_exceeded ..."), every later file
    is left UNSCANNED (no result entry at all -- an unscanned
    file is never treated as verified), and the batch result
    records complete=False INDEPENDENTLY of the per-file
    entries (F033-01-C batch rule). Over-limit state stays
    UNAVAILABLE; the budget is never "passed" by reading first
    and reporting afterwards.

Streaming hash (F033-01-D, ACCEPT_WITH_CONDITIONS):
  * Both modes read 1 MiB chunks from the single fd and update
    the SHA-256 hasher chunk by chunk; the hash input is exactly
    the byte sequence read between the two fstats, identical to
    the pre-F033 join-then-hash input.
  * The two modes are DISTINCT APIS (ruling condition 7):
    read_hash() returns a HashRead, a result type that has NO
    body field at all -- hash-only callers cannot receive a body
    through it, by construction, not by a data=None convention.
    read_consistent() is the body mode and returns ConsistentRead.
  * All D5 conditions are preserved in both modes: same fd,
    fstat before/after, path-identity checks before and after,
    expected_identity binding, one retry on detected change, and
    in body mode parse is applied to the very bytes that were
    hashed (the joined chunks), never to a second fetch.

Retry rules (written down per F033-01-A; these bind both modes):
  1. Change detected during an attempt (identity tuple, path
     identity, or byte-count mismatch) -> retry the whole read
     exactly once; still unstable -> STALE.
  2. Pre-read per-file cap refusal (st_size > cap) -> NO retry;
     UNAVAILABLE with the file_size detail.
  3. Growth past the cap during an attempt -> abort the attempt
     and treat it as a change: retry exactly once. On the retry:
     stably over the cap -> UNAVAILABLE (the retry's own refusal
     detail: file_size if its fstat already exceeds, grew_past_cap
     if it grows past again); otherwise unstable -> STALE;
     stable and within the cap -> OK.
  4. Retained-cap refusal -> NO retry; UNAVAILABLE with the
     retained_cap_exceeded detail.
  5. Non-regular file / OSError -> UNAVAILABLE, no retry
     (unchanged pre-F033 behaviour).
  6. Batch-budget exhaustion inside a read (the read was given
     an I/O allowance by read_batch() and the cumulative I/O
     reached it) -> NO retry (a retry would consume more of the
     same exhausted budget); UNAVAILABLE with the
     batch_budget_exceeded detail.

====================================================================
F057 round (design-review): cumulative I/O accounting,
reserve-before-allocate, and the decided batch budget.

F057-01 -- total_bytes_read: every read result now also carries
``total_bytes_read``, the sum of bytes ACTUALLY read from the
file descriptor across ALL attempts (first attempt + the one
retry), including chunks that were subsequently refused by the
retained cap and bytes read before a mid-read OSError aborted
the attempt. ``bytes_read`` keeps its pre-F057 meaning (bytes
read in the FINAL attempt). The counter is incremented the
moment os.read() returns, before any cap decision, so no read
byte escapes the accounting. read_batch() budgets on
total_bytes_read; BatchReadResult.bytes_read_total is the sum
of the per-file total_bytes_read values.

F057-02 -- reserve BEFORE allocating: a chunk read reserves
its PLANNED read size in the retained account before os.read()
is called and releases the shortfall when the read returns
fewer bytes; the join in read_consistent() reserves the full
planned joined size (the sum of the chunk lengths) BEFORE
b"".join runs. No body buffer is ever allocated first and
accounted afterwards. (The parse-result reservation remains
after parse returns, necessarily: the result does not exist
before the call. Its contract is the bounded one stated in
the (A) scope paragraph above.)
"""
import hashlib
import os
import stat as stat_module
import threading
from dataclasses import dataclass, field
from datetime import datetime

# F033-01-A: per-file cap (ruled ACCEPT, design-review).
MAX_FILE_BYTES = 1 << 26            # 67,108,864 bytes = 64 MiB

# F033-01-B item A: retained-memory cap (candidate value kept from
# the proposal; the ACCOUNTING DEFINITION is what the ruling
# corrected -- see the module docstring).
RETAINED_MEMORY_CAP_BYTES = 1 << 28  # 268,435,456 bytes = 256 MiB

# F033-01-B item B: batch cumulative-read budget. The VALUE was
# DECIDED by design-review section 5 after the D6
# measurements: 128 MiB = 134,217,728 bytes (OPEN_ISSUES item 45
# closed by that ruling). It is a hard cumulative LIMIT on the
# total I/O of one read_batch() scan (F057-01 accounting: every
# attempt's bytes count), not a stop guideline.
BATCH_CUMULATIVE_BUDGET_BYTES = 1 << 27  # 134,217,728 = 128 MiB

# Deprecated alias kept for the F033 round's callers/tests: it
# used to name the PROVISIONAL 1 GiB mechanism placeholder. It
# now names the DECIDED value above; the provisional mechanism
# no longer exists.
BATCH_CUMULATIVE_BUDGET_BYTES_PROVISIONAL = \
    BATCH_CUMULATIVE_BUDGET_BYTES

CHUNK_BYTES = 1 << 20               # 1 MiB streaming chunk


@dataclass
class ConsistentRead:
    status: str                 # "OK" | "STALE" | "UNAVAILABLE"
    data: bytes = None          # the read bytes (OK only)
    sha256: str = None          # SHA-256 of data (OK only)
    parsed: object = None       # parse(data) result (OK only, if given)
    attempts: int = 0
    detail: str = ""
    # F020-03: timezone-aware ISO 8601 completion time of the SAME
    # successful attempt that produced sha256 (OK only).
    read_completed_at: str = None
    # F033-01: bytes actually read from the fd in the final
    # attempt (0 when the pre-read fstat refused the file).
    bytes_read: int = 0
    # F057-01: bytes actually read from the fd across ALL
    # attempts (first attempt + retry), including chunks the
    # retained cap refused and bytes read before a mid-read
    # OSError. This is the quantity the (B) batch budget
    # accounts; bytes_read above keeps its final-attempt
    # meaning.
    total_bytes_read: int = 0
    # F033-01: retained-memory reservation held by this result
    # (body-mode OK results only). Plain attributes, not dataclass
    # fields: they are bookkeeping, not result content.
    _account: object = field(default=None, repr=False, compare=False)
    _held_bytes: int = field(default=0, repr=False, compare=False)

    def release(self):
        """Return this result's retained-memory reservation to
        its account (F033-01-B item A). Idempotent; a no-op for
        results that hold nothing. Callers sharing one
        RetainedMemoryAccount across reads must release results
        they no longer need, or later reads may be refused."""
        if self._account is not None and self._held_bytes:
            self._account.release(self._held_bytes)
            self._held_bytes = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.release()
        return False


@dataclass(frozen=True)
class HashRead:
    """Hash-only read result (F033-01-D). This type has NO body
    field by construction: a caller of read_hash() cannot receive
    the file's bytes through the result, whatever it does."""
    status: str                 # "OK" | "STALE" | "UNAVAILABLE"
    sha256: str = None          # SHA-256 of the read bytes (OK only)
    size: int = None            # bytes in the read body (OK only)
    bytes_read: int = 0         # bytes read in the final attempt
    # F057-01: bytes read across ALL attempts (see
    # ConsistentRead.total_bytes_read). A count, never a body:
    # the R9 type-level body-freedom of this result is unchanged.
    total_bytes_read: int = 0
    attempts: int = 0
    detail: str = ""
    read_completed_at: str = None


class RetainedMemoryAccount:
    """Thread-safe accounting of simultaneously retained body
    bytes (F033-01-B item A; the definition is in the module
    docstring). One account may be shared across concurrent
    reads; reservations that cannot be satisfied are refused,
    never queued."""

    def __init__(self, cap_bytes=RETAINED_MEMORY_CAP_BYTES):
        if cap_bytes <= 0:
            raise ValueError("cap_bytes must be positive")
        self.cap_bytes = cap_bytes
        self._current = 0
        self._peak = 0
        self._lock = threading.Lock()

    def try_acquire(self, n):
        """Reserve n bytes; True on success, False (no change)
        if the reservation would exceed the cap."""
        if n < 0:
            raise ValueError("cannot acquire a negative amount")
        with self._lock:
            if self._current + n > self.cap_bytes:
                return False
            self._current += n
            if self._current > self._peak:
                self._peak = self._current
            return True

    def release(self, n):
        if n < 0:
            raise ValueError("cannot release a negative amount")
        with self._lock:
            if n > self._current:
                raise ValueError(
                    "release of %d exceeds retained %d"
                    % (n, self._current))
            self._current -= n

    @property
    def current(self):
        with self._lock:
            return self._current

    @property
    def peak(self):
        with self._lock:
            return self._peak


class _NonRegularFile(Exception):
    """The opened descriptor is not a regular file (R017-04)."""


@dataclass
class _Attempt:
    outcome: str    # ok | unstable | over_limit_size |
                    # over_limit_grew | retained_refused |
                    # budget_exceeded
    chunks: object = None       # body mode OK: list of chunks
    total: int = 0              # bytes read in this attempt
    sha256: str = None          # streaming hash (OK only)
    held_chunks: int = 0        # chunk bytes reserved in account
    detail: str = ""


def _identity(stat_result):
    return (stat_result.st_dev, stat_result.st_ino,
            stat_result.st_size, stat_result.st_mtime_ns,
            getattr(stat_result, "st_ctime_ns", None))


def _read_once(path, keep_body, between_reads_hook=None,
               expected_identity=None, per_file_cap=MAX_FILE_BYTES,
               account=None, after_chunk_hook=None,
               io_box=None, io_allowance=None):
    """One attempt under the D5 + F033-01 contracts.

    Returns an _Attempt; raises _NonRegularFile / OSError.
    between_reads_hook: test-only seam, invoked between the read
    loop and the closing fstat (unchanged pre-F033 semantics).
    after_chunk_hook: test-only seam, invoked with the cumulative
    byte count after each chunk is counted, BEFORE the cap-abort
    decision for that chunk.
    io_box / io_allowance (F057-01 + the review R57 section 5 hard
    budget): io_box is a one-element list the caller owns; every
    byte os.read() returns is added to io_box[0] the moment the
    read returns, BEFORE any cap decision, so refused chunks and
    bytes read before a mid-read OSError are all counted, across
    every attempt the caller runs. io_allowance, when given, is
    the cumulative I/O this read call may still consume: each
    chunk's planned size is clamped to the remaining allowance,
    and the attempt aborts with outcome "budget_exceeded" when
    the allowance is exhausted before EOF -- cumulative I/O
    therefore never exceeds the allowance.
    """
    # O_NONBLOCK: opening a FIFO read-only would otherwise block
    # until a writer appears. It has no effect on regular files.
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    # held: chunk bytes currently reserved in `account` by this
    # attempt (body mode only; hash mode reserves transiently per
    # chunk and releases each chunk as soon as it is hashed).
    held = 0

    def release_held():
        nonlocal held
        if held and account is not None:
            account.release(held)
        held = 0

    try:
        before = os.fstat(fd)
        if not stat_module.S_ISREG(before.st_mode):
            raise _NonRegularFile(
                "not a regular file: %s" % (path,))
        # R017-04 binding: the file actually opened must be the file
        # the caller's validation approved -- checked BEFORE reading.
        if expected_identity is not None and \
                (before.st_dev, before.st_ino) != tuple(expected_identity):
            return _Attempt("unstable")
        # Condition 4: the path must still name the opened file.
        path_stat = os.stat(path)
        if (path_stat.st_dev, path_stat.st_ino) != \
                (before.st_dev, before.st_ino):
            return _Attempt("unstable")
        # F033-01-A: the fstat right after open, before the first
        # read, refuses an over-cap file without reading one byte.
        if before.st_size > per_file_cap:
            return _Attempt(
                "over_limit_size",
                detail="over_limit: file_size=%d per_file_cap=%d"
                       % (before.st_size, per_file_cap))
        hasher = hashlib.sha256()
        chunks = [] if keep_body else None
        total = 0
        while True:
            # F057-02: the PLANNED read size is computed and
            # reserved BEFORE os.read() allocates the chunk.
            # While bytes remain up to the size observed at
            # open, the plan is bounded by that remainder (so a
            # small file never reserves a full chunk); at or
            # past it, the next read is an EOF/growth probe
            # whose plan is bounded by the observed size (at
            # least 1, at most one chunk) -- growth beyond it
            # is caught by the closing fstat identity check,
            # the byte-count check, and the per-file cap
            # monitor below.
            remaining_known = before.st_size - total
            if remaining_known > 0:
                planned = min(CHUNK_BYTES, remaining_known)
            else:
                planned = min(CHUNK_BYTES,
                              max(before.st_size, 1))
            if io_allowance is not None:
                io_remaining = io_allowance - (
                    io_box[0] if io_box is not None else 0)
                if io_remaining <= 0:
                    # OBS-1 (red-team gate on the F057 round):
                    # when every byte the open-time fstat
                    # promised has been read and the allowance
                    # is EXACTLY consumed, the only thing left
                    # is the EOF probe -- and a probe read at
                    # EOF returns 0 bytes, consuming no I/O.
                    # Refusing here made an exactly-fitting
                    # file UNAVAILABLE even though its full
                    # read stayed within the budget. Prove EOF
                    # without consuming bytes instead: an
                    # fstat showing the size still equals the
                    # open-time size proves no growth, and the
                    # closing identity checks below (size is
                    # part of _identity, alongside mtime/ctime)
                    # still guard the window after this point
                    # -- a rewrite or growth from here is
                    # caught there and retried per policy. If
                    # the size HAS changed, fall through to the
                    # refusal: the read is not provably at
                    # EOF within the allowance.
                    if remaining_known <= 0 and \
                            os.fstat(fd).st_size == \
                            before.st_size:
                        break
                    release_held()
                    return _Attempt(
                        "budget_exceeded", total=total,
                        detail="over_limit: batch_budget_exceeded "
                               "bytes_read=%d batch_budget=%d"
                               % (io_box[0] if io_box is not None
                                  else 0, io_allowance))
                # The plan never exceeds the remaining
                # allowance: cumulative I/O is hard-capped.
                planned = min(planned, io_remaining)
            if account is not None:
                if not account.try_acquire(planned):
                    release_held()
                    return _Attempt(
                        "retained_refused", total=total,
                        detail="over_limit: retained_cap_exceeded "
                               "retained=%d retained_cap=%d"
                               % (account.current,
                                  account.cap_bytes))
            chunk = os.read(fd, planned)
            n = len(chunk)
            # F057-01: count the bytes the moment the read
            # returns, BEFORE any cap decision -- a chunk the
            # retained cap or the growth monitor refuses below,
            # and bytes read before a later OSError, are all
            # real I/O and all counted.
            if io_box is not None:
                io_box[0] += n
            if account is not None and n < planned:
                # Short read (incl. EOF): release the part of
                # the reservation no buffer ever used.
                account.release(planned - n)
            if keep_body and account is not None:
                held += n
            total += n
            if not chunk:
                break
            if after_chunk_hook is not None:
                after_chunk_hook(total)
            # F033-01-A: cumulative growth monitoring -- the
            # attempt aborts the moment the bytes actually read
            # exceed the cap; nothing from this attempt is used.
            if total > per_file_cap:
                if account is not None and not keep_body:
                    account.release(n)   # the transient chunk
                release_held()
                return _Attempt(
                    "over_limit_grew", total=total,
                    detail="over_limit: grew_past_cap "
                           "bytes_read=%d per_file_cap=%d"
                           % (total, per_file_cap))
            hasher.update(chunk)
            if keep_body:
                chunks.append(chunk)
            elif account is not None:
                # Hash-only mode retains nothing beyond the one
                # transient chunk buffer.
                account.release(n)
        if between_reads_hook is not None:
            between_reads_hook()
        after = os.fstat(fd)
        if _identity(before) != _identity(after):
            release_held()
            return _Attempt("unstable", total=total)
        # Condition 4, closing side: the path must STILL name the
        # file that was actually read (a symlink retarget or rename
        # swap during the read must not go unnoticed).
        try:
            path_stat_after = os.stat(path)
        except OSError:
            release_held()
            return _Attempt("unstable", total=total)
        if (path_stat_after.st_dev, path_stat_after.st_ino) != \
                (after.st_dev, after.st_ino):
            release_held()
            return _Attempt("unstable", total=total)
        if total != after.st_size:
            release_held()
            return _Attempt("unstable", total=total)
        return _Attempt("ok", chunks=chunks, total=total,
                        sha256=hasher.hexdigest(), held_chunks=held)
    except Exception:
        # A shared account must never leak reservations through an
        # exception path (OSError mid-read, hook failure, ...).
        release_held()
        raise
    finally:
        os.close(fd)


def _run_attempts(path, keep_body, between_reads_hook,
                  expected_identity, per_file_cap, account,
                  after_chunk_hook, io_allowance=None):
    """The F033-01 retry policy (module docstring, retry rules
    1-6). Returns (kind, attempt_or_None, attempts, detail,
    bytes_read_of_final_attempt, total_bytes_read) with kind in
    {"ok", "stale", "unavailable"}. total_bytes_read (F057-01)
    accumulates EVERY attempt's I/O in one io_box shared across
    the attempts of this call: retries never reset it."""
    io_box = [0]
    attempts = 0
    while attempts < 2:
        attempts += 1
        try:
            att = _read_once(path, keep_body, between_reads_hook,
                             expected_identity, per_file_cap,
                             account, after_chunk_hook,
                             io_box=io_box,
                             io_allowance=io_allowance)
        except _NonRegularFile as exc:
            return ("unavailable", None, attempts, str(exc), 0,
                    io_box[0])
        except OSError as exc:
            return ("unavailable", None, attempts,
                    "read failed: %s" % exc, 0, io_box[0])
        if att.outcome == "ok":
            return ("ok", att, attempts, "", att.total, io_box[0])
        if att.outcome == "over_limit_size":
            # Rule 2: deterministic refusal, no retry.
            return ("unavailable", None, attempts, att.detail, 0,
                    io_box[0])
        if att.outcome == "retained_refused":
            # Rule 4: no retry.
            return ("unavailable", None, attempts, att.detail,
                    att.total, io_box[0])
        if att.outcome == "budget_exceeded":
            # Rule 6: no retry -- a retry would consume more of
            # the same exhausted batch budget.
            return ("unavailable", None, attempts, att.detail,
                    att.total, io_box[0])
        if att.outcome == "over_limit_grew":
            # Rule 3: treated as a change -- one retry; a second
            # growth is a stable refusal.
            if attempts == 2:
                return ("unavailable", None, attempts, att.detail,
                        att.total, io_box[0])
            continue
        # unstable (rule 1)
        if attempts == 2:
            return ("stale", None, attempts,
                    "file changed during read on both attempts",
                    att.total, io_box[0])
    raise AssertionError("unreachable")


def _now_iso():
    return datetime.now().astimezone().isoformat()


def read_hash(path, between_reads_hook=None, expected_identity=None,
              *, per_file_cap_bytes=None, retained_account=None,
              _after_chunk_hook=None, _io_budget=None):
    """Hash-only read (F033-01-D): the D5 consistent read WITHOUT
    the body. Returns a HashRead -- a type with no body field, so
    the body cannot be obtained from the result by construction.
    Retained memory is one transient chunk buffer at a time.
    _io_budget is the read_batch() seam (F057): a cumulative I/O
    allowance for this call; the read never consumes more."""
    kind, att, attempts, detail, bytes_read, total_io = \
        _run_attempts(
            path, False, between_reads_hook, expected_identity,
            MAX_FILE_BYTES if per_file_cap_bytes is None
            else per_file_cap_bytes,
            retained_account, _after_chunk_hook,
            io_allowance=_io_budget)
    if kind != "ok":
        return HashRead(status="STALE" if kind == "stale"
                        else "UNAVAILABLE",
                        bytes_read=bytes_read,
                        total_bytes_read=total_io,
                        attempts=attempts,
                        detail=detail)
    return HashRead(status="OK", sha256=att.sha256, size=att.total,
                    bytes_read=att.total, total_bytes_read=total_io,
                    attempts=attempts,
                    read_completed_at=_now_iso())


def read_consistent(path, parse=None, between_reads_hook=None,
                    expected_identity=None, *,
                    per_file_cap_bytes=None, retained_account=None,
                    _after_chunk_hook=None, _io_budget=None):
    """Read `path` under the D5 contract (body mode).

    parse: optional callable applied to the same bytes that were
    hashed. between_reads_hook: test-only seam, invoked between
    the read and the closing fstat of each attempt.
    expected_identity: optional (st_dev, st_ino) pair captured by
    an earlier allowed-path validation (R017-04); the opened file
    must match it before any byte is read. per_file_cap_bytes /
    retained_account: F033-01 controls; defaults are the ruled
    per-file cap and a private per-call retained-memory account.

    On OK, the result's read_completed_at is a timezone-aware
    ISO 8601 timestamp taken inside the successful attempt, bound
    to the returned sha256 (F020-03), and the result holds its
    body buffer's retained-memory reservation until release().
    """
    account = retained_account \
        if retained_account is not None \
        else RetainedMemoryAccount()
    kind, att, attempts, detail, bytes_read, total_io = \
        _run_attempts(
            path, True, between_reads_hook, expected_identity,
            MAX_FILE_BYTES if per_file_cap_bytes is None
            else per_file_cap_bytes,
            account, _after_chunk_hook, io_allowance=_io_budget)
    if kind != "ok":
        return ConsistentRead(
            status="STALE" if kind == "stale" else "UNAVAILABLE",
            attempts=attempts, detail=detail,
            bytes_read=bytes_read, total_bytes_read=total_io)
    # F057-02: reserve the planned joined size BEFORE joining.
    # The planned size is exact (the sum of the chunk lengths);
    # while the join runs, the chunk buffers are still reserved,
    # so the chunks AND the joined body coexist under the
    # account -- the F033-01-R3 peak the retained accounting
    # must cover. No allocation precedes its reservation.
    held = att.held_chunks
    joined_size = sum(len(c) for c in att.chunks)
    if not account.try_acquire(joined_size):
        if held:
            account.release(held)
        return ConsistentRead(
            status="UNAVAILABLE", attempts=attempts,
            detail="over_limit: retained_cap_exceeded "
                   "retained=%d retained_cap=%d"
                   % (account.current, account.cap_bytes),
            bytes_read=att.total, total_bytes_read=total_io)
    data = b"".join(att.chunks)
    held += len(data)
    try:
        # Parse runs while chunks + joined body are both still
        # reserved (the parse window is inside the accounting).
        parsed = parse(data) if parse is not None else None
    except Exception:
        account.release(held)
        raise
    if isinstance(parsed, (bytes, bytearray, memoryview)):
        if not account.try_acquire(len(parsed)):
            account.release(held)
            return ConsistentRead(
                status="UNAVAILABLE", attempts=attempts,
                detail="over_limit: retained_cap_exceeded "
                       "retained=%d retained_cap=%d"
                       % (account.current, account.cap_bytes),
                bytes_read=att.total, total_bytes_read=total_io)
        held += len(parsed)
    if att.held_chunks:
        account.release(att.held_chunks)
        held -= att.held_chunks
    result = ConsistentRead(
        status="OK", data=data, sha256=att.sha256, parsed=parsed,
        attempts=attempts, read_completed_at=_now_iso(),
        bytes_read=att.total, total_bytes_read=total_io)
    result._account = account
    result._held_bytes = held
    return result


def create_in_place_parent_revision(path, parse=None,
                                    between_reads_hook=None,
                                    expected_identity=None, *,
                                    per_file_cap_bytes=None,
                                    retained_account=None):
    """Build an in_place parent_revision from ONE consistent read.

    F020-03: returns (parent_revision, result). parent_revision is
    {"form": "in_place", "sha256": ..., "checked_at": ...} with
    BOTH values taken from the single OK read -- the sha256 of
    the bytes actually read, and that same attempt's
    read_completed_at as checked_at. On a non-OK read,
    parent_revision is None and result carries the status; no
    revision may be built from a failed or unstable read.

    F033-01 migration (R8/R9): building a revision needs only the
    hash and the completion time, so with parse=None (the normal
    case) this now goes through the HASH-ONLY API and the
    returned result is a HashRead, which carries no body at all.
    CONTRACT CHANGED (see D1_D5_MAPPING, F033 section): the
    second return value was a ConsistentRead whose .data held the
    body (no caller used it); it is now a HashRead. If a caller
    passes parse, the legacy body-mode path is used and the
    result is a ConsistentRead, exactly as before.
    """
    if parse is not None:
        result = read_consistent(
            path, parse=parse,
            between_reads_hook=between_reads_hook,
            expected_identity=expected_identity,
            per_file_cap_bytes=per_file_cap_bytes,
            retained_account=retained_account)
        if result.status != "OK":
            return None, result
        return {"form": "in_place",
                "sha256": result.sha256,
                "checked_at": result.read_completed_at}, result
    result = read_hash(
        path, between_reads_hook=between_reads_hook,
        expected_identity=expected_identity,
        per_file_cap_bytes=per_file_cap_bytes,
        retained_account=retained_account)
    if result.status != "OK":
        return None, result
    return {"form": "in_place",
            "sha256": result.sha256,
            "checked_at": result.read_completed_at}, result


def check_partial_applicability(path, expected_sha256, parse=None,
                                between_reads_hook=None,
                                expected_identity=None, *,
                                per_file_cap_bytes=None,
                                retained_account=None):
    """Read `path` and judge whether a partial record applies to it.

    This is the caller-side comparison the external reviewer required in the
    design-review audit (section 5, note 1): the partial
    record's parent_revision pins the parent body's hash at creation
    time. If the body's current hash differs, the partial record is
    STALE for the current body -- the returned result carries status
    "STALE" and no data/parsed payload, so the caller cannot
    accidentally apply the annotation to a changed body. On a match
    the OK result of the underlying consistent read is returned
    unchanged. UNAVAILABLE propagates as-is.

    This is a BODY-mode API by design: on a match the caller
    applies the partial record to the very body returned here, so
    the body is part of its contract (F019/F021 regression tests
    pin this). A caller that needs ONLY the hash comparison --
    not the body -- should use read_hash() and compare the
    returned sha256 itself (F033-01-D).

    F021-05 (design-review): expected_identity is accepted
    here exactly as in create_in_place_parent_revision() and passed
    through to read_consistent() unchanged, so a caller that ran
    the allowed-path validation (R017-04) can bind BOTH partial-
    record paths to the validated (st_dev, st_ino) identity. An
    identity mismatch is a change-during-read: one retry, then
    STALE with no payload.
    """
    result = read_consistent(path, parse=parse,
                             between_reads_hook=between_reads_hook,
                             expected_identity=expected_identity,
                             per_file_cap_bytes=per_file_cap_bytes,
                             retained_account=retained_account)
    if result.status != "OK":
        return result
    if result.sha256 != expected_sha256:
        result.release()
        return ConsistentRead(
            status="STALE", attempts=result.attempts,
            detail="current body hash %s does not match the partial "
                   "record's parent_revision hash %s; the partial "
                   "record must not be applied to the current body"
                   % (result.sha256, expected_sha256),
            bytes_read=result.bytes_read,
            total_bytes_read=result.total_bytes_read)
    return result


@dataclass
class BatchReadResult:
    """read_batch() outcome (F033-01-B item B + F033-01-C).

    complete=False is recorded INDEPENDENTLY of the per-file
    entries whenever the cumulative budget stopped the scan:
    files in `unscanned` have NO entry in `results` and must
    never be treated as verified."""
    complete: bool
    results: dict               # str(path) -> HashRead | ConsistentRead
    unscanned: list             # str(path)s never attempted
    # F057-01: cumulative bytes actually read across ALL
    # attempts of all files (the sum of the per-file
    # total_bytes_read values) -- the quantity the (B) budget
    # limits. Never exceeds budget_bytes when a budget applied.
    bytes_read_total: int
    budget_bytes: int           # the budget that was applied
    stopped_reason: str = ""    # detail code when complete=False

    def status_for(self, path):
        """The recorded status for one path: a result status,
        "UNSCANNED" for a file the budget stop left unattempted,
        or None for a path that was not part of the batch."""
        key = str(path)
        if key in self.results:
            return self.results[key].status
        if key in self.unscanned:
            return "UNSCANNED"
        return None


def read_batch(paths, mode="hash", batch_budget_bytes=None, *,
               parse=None, per_file_cap_bytes=None,
               retained_account=None):
    """Read a batch of paths under the (B) cumulative budget.

    mode "hash" (default) uses read_hash(); mode "body" uses
    read_consistent() (parse applies there). The budget is a
    HARD cumulative limit (review R57 section 5; module docstring):
    the accounting quantity is total_bytes_read (F057-01 --
    every attempt counts). Before each file, if the cumulative
    total already reached the budget, or the file's own size
    exceeds the REMAINING budget, the file is NOT read: it
    receives an UNAVAILABLE entry with attempts=0 and the
    batch_budget_exhausted detail, every later file is left
    unscanned, and the batch is recorded incomplete.
    Otherwise the read runs with an I/O allowance equal to the
    remaining budget, which clamps every chunk plan, so the
    cumulative I/O can never exceed the budget; a read aborted
    by the allowance keeps its own UNAVAILABLE entry (detail
    batch_budget_exceeded) and stops the batch the same way.
    With batch_budget_bytes=None the DECIDED value
    (BATCH_CUMULATIVE_BUDGET_BYTES, 128 MiB) applies.

    Body mode and the (A) retained cap (F-RT-3): the batch
    result holds every OK body simultaneously, so the retained
    cap must bind the batch as a whole. If retained_account is
    None, read_batch creates ONE account shared by all reads
    in the batch; a caller-supplied account is used as-is.
    When a body-mode read is refused by the retained cap, the
    batch stops: the refused file keeps its UNAVAILABLE
    entry, later files are left unscanned, and the batch is
    recorded incomplete (complete=False, stopped_reason =
    the refusal detail) -- the same marking as the budget
    stop. Hash mode is unchanged: it retains nothing beyond
    one transient chunk buffer per read.
    """
    if mode not in ("hash", "body"):
        raise ValueError("mode must be 'hash' or 'body'")
    budget = BATCH_CUMULATIVE_BUDGET_BYTES \
        if batch_budget_bytes is None else batch_budget_bytes
    # F-RT-3: one shared retained-memory account for the whole
    # body-mode batch when the caller supplies none. Passing
    # None through would give every read a private per-call
    # account, and the (A) cap would never bind the bodies the
    # batch result holds simultaneously.
    account = retained_account
    if mode == "body" and account is None:
        account = RetainedMemoryAccount()
    results = {}
    unscanned = []
    total = 0
    complete = True
    stopped_reason = ""
    paths = list(paths)

    def exhausted_entry():
        detail = ("over_limit: batch_budget_exhausted "
                  "bytes_read=%d batch_budget=%d"
                  % (total, budget))
        if mode == "hash":
            entry = HashRead(
                status="UNAVAILABLE", bytes_read=0, attempts=0,
                detail=detail)
        else:
            entry = ConsistentRead(
                status="UNAVAILABLE", attempts=0, detail=detail,
                bytes_read=0)
        return entry, detail

    for i, p in enumerate(paths):
        key = str(p)
        remaining = budget - total
        if remaining <= 0:
            entry, detail = exhausted_entry()
            results[key] = entry
            complete = False
            stopped_reason = detail
            unscanned = [str(q) for q in paths[i + 1:]]
            break
        # review R57 section 5: stop BEFORE the read when the
        # remaining budget cannot cover the file. The size is
        # the pre-read knowledge from stat; the chunk-level
        # allowance below is the hard guarantee behind it (a
        # file that grows past its stat size mid-read is still
        # stopped at the allowance, and a file whose size
        # cannot be stat'ed is read under the allowance alone).
        try:
            size = os.path.getsize(p)
        except OSError:
            size = None
        if size is not None and size > remaining:
            entry, detail = exhausted_entry()
            results[key] = entry
            complete = False
            stopped_reason = detail
            unscanned = [str(q) for q in paths[i + 1:]]
            break
        if mode == "hash":
            res = read_hash(p, per_file_cap_bytes=per_file_cap_bytes,
                            retained_account=retained_account,
                            _io_budget=remaining)
        else:
            res = read_consistent(
                p, parse=parse,
                per_file_cap_bytes=per_file_cap_bytes,
                retained_account=account,
                _io_budget=remaining)
        results[key] = res
        total += res.total_bytes_read
        if res.status == "UNAVAILABLE" and res.detail.startswith(
                "over_limit: batch_budget_exceeded"):
            # The allowance stopped this read mid-file: the
            # batch is incomplete, recorded with the batch-level
            # exhausted detail (its bytes_read is the FINAL
            # cumulative total, which the allowance kept within
            # the budget); later files are unscanned.
            complete = False
            stopped_reason = (
                "over_limit: batch_budget_exhausted "
                "bytes_read=%d batch_budget=%d" % (total, budget))
            unscanned = [str(q) for q in paths[i + 1:]]
            break
        if mode == "body" and res.status == "UNAVAILABLE" \
                and res.detail.startswith(
                    "over_limit: retained_cap_exceeded"):
            # F-RT-3: the retained cap refused this read, so
            # the batch cannot hold the remaining bodies under
            # the cap. Stop and record the batch incomplete,
            # exactly as the (B) budget stop does; later files
            # are left unscanned, never treated as verified.
            complete = False
            stopped_reason = res.detail
            unscanned = [str(q) for q in paths[i + 1:]]
            break
    return BatchReadResult(complete=complete, results=results,
                           unscanned=unscanned,
                           bytes_read_total=total,
                           budget_bytes=budget,
                           stopped_reason=stopped_reason)
