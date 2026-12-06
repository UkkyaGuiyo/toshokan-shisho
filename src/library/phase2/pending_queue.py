"""Phase 2 lab implementation: PENDING_CLASSIFICATION queue.

Implements pending_classification_queue_spec.md (R017-01,
Q-01/Q-02/Q-03, Q022-01, Q023-02, Q024-01) against synthetic
lab data:

  * A target whose canonicality no seed rule can determine is
    NEVER auto-registered as A/B and its body is NEVER read; it
    waits in this queue as PENDING (spec sections 1-3).
  * EXCLUDED targets never enter the queue; they are recorded
    as one line in the append-only exclusion log
    (exclusion_log.jsonl, spec section 4).
  * Queue persistence (spec section 5): every update is
    temp-file -> content fsync -> atomic rename -> directory
    fsync, under an flock on the shared lock file, and is only
    complete after a re-read confirms the change landed.
    Startup validation is strict: any format violation,
    duplicate queue_id, or duplicate PENDING locator is
    corruption and halts ingestion (Fail Closed).
  * DROPPED requires a drop object whose reference fields are
    validated INDEPENDENTLY per attribute (Q023-02):
    decision_ref is required iff dropped_by == "human";
    basis_ref is required iff drop_reason == "OUT_OF_SCOPE";
    disappearance_evidence_ref is required iff
    drop_reason == "TARGET_GONE"; each is null otherwise.
    OUT_OF_SCOPE alone never requires decision_ref, but a
    human drop always does (Q024-01).
  * Exclusion-log appends (spec section 4): one line per
    target, serialized by flock on the SAME lock file as the
    queue body, the append + file fsync performed as one unit
    under the lock; on FIRST creation the parent directory is
    fsynced as well (Q022-01). A failed append halts the whole
    ingestion -- an unrecordable exclusion must never be
    silently dropped.
"""
import fcntl
import json
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent
                       / "phase1"))
from ulid_issuance import MonotonicULIDIssuer, ULIDRegistry  # noqa: E402

REASONS = ("NO_SEED_RULE_MATCH", "SEED_RULE_CONFLICT",
           "CANONICALITY_UNVERIFIABLE")
EXCLUSION_RESULTS = ("CLEAR", "EXCLUDED", "UNVERIFIABLE")
HOLDING_STATES = ("PENDING", "RELEASED", "DROPPED")
DROP_REASONS = ("USER_DECISION", "TARGET_GONE", "OUT_OF_SCOPE")
DROPPED_BY = ("human", "clerk_verification")
DECIDED_BY = ("seed_rule", "human")


class QueueError(RuntimeError):
    """Base for queue contract failures."""


class QueueValidationError(QueueError):
    """A record or transition violates the spec's format."""


class QueueCorruptError(QueueError):
    """The persisted queue / exclusion log fails strict
    validation. Fail Closed: ingestion halts."""


class QueueHaltError(QueueError):
    """Processing must stop (e.g. UNVERIFIABLE exclusion check,
    or a failed write)."""


def _is_tz_iso(value):
    if not isinstance(value, str):
        return False
    try:
        from datetime import datetime
        dt = datetime.fromisoformat(value)
    except ValueError:
        return False
    return dt.tzinfo is not None


def _nonblank(value):
    return isinstance(value, str) and value.strip() != ""


def validate_drop(drop, where="drop"):
    """Independent per-attribute reference validation
    (Q023-02 / Q024-01). Raises QueueValidationError."""
    if not isinstance(drop, dict):
        raise QueueValidationError("%s: not an object" % where)
    if not _is_tz_iso(drop.get("dropped_at")):
        raise QueueValidationError(
            "%s.dropped_at: not a TZ-aware ISO 8601 string" % where)
    if drop.get("dropped_by") not in DROPPED_BY:
        raise QueueValidationError(
            "%s.dropped_by: %r not in %s"
            % (where, drop.get("dropped_by"), DROPPED_BY))
    if drop.get("drop_reason") not in DROP_REASONS:
        raise QueueValidationError(
            "%s.drop_reason: %r not in %s"
            % (where, drop.get("drop_reason"), DROP_REASONS))
    # decision_ref: decided by dropped_by ONLY.
    if drop["dropped_by"] == "human":
        if not _nonblank(drop.get("decision_ref")):
            raise QueueValidationError(
                "%s.decision_ref: required when dropped_by is "
                "'human' (Q024-01)" % where)
    elif drop.get("decision_ref") is not None:
        raise QueueValidationError(
            "%s.decision_ref: must be null unless dropped_by "
            "is 'human'" % where)
    # basis_ref: decided by drop_reason ONLY.
    if drop["drop_reason"] == "OUT_OF_SCOPE":
        if not _nonblank(drop.get("basis_ref")):
            raise QueueValidationError(
                "%s.basis_ref: required when drop_reason is "
                "OUT_OF_SCOPE (Q023-02)" % where)
    elif drop.get("basis_ref") is not None:
        raise QueueValidationError(
            "%s.basis_ref: must be null unless drop_reason is "
            "OUT_OF_SCOPE" % where)
    # disappearance_evidence_ref: TARGET_GONE only.
    if drop["drop_reason"] == "TARGET_GONE":
        if not _nonblank(drop.get("disappearance_evidence_ref")):
            raise QueueValidationError(
                "%s.disappearance_evidence_ref: required when "
                "drop_reason is TARGET_GONE" % where)
    elif drop.get("disappearance_evidence_ref") is not None:
        raise QueueValidationError(
            "%s.disappearance_evidence_ref: must be null "
            "unless drop_reason is TARGET_GONE" % where)


def validate_release(release, where="release"):
    if not isinstance(release, dict):
        raise QueueValidationError("%s: not an object" % where)
    if release.get("decided_by") not in DECIDED_BY:
        raise QueueValidationError(
            "%s.decided_by: %r not in %s"
            % (where, release.get("decided_by"), DECIDED_BY))
    if release["decided_by"] == "seed_rule" and \
            not _nonblank(release.get("rule_id")):
        raise QueueValidationError(
            "%s.rule_id: required when decided_by is "
            "'seed_rule'" % where)
    if release["decided_by"] == "human" and \
            release.get("rule_id") is not None:
        raise QueueValidationError(
            "%s.rule_id: must be null when decided_by is "
            "'human'" % where)
    if not _is_tz_iso(release.get("decided_at")):
        raise QueueValidationError(
            "%s.decided_at: not a TZ-aware ISO 8601 string"
            % where)
    if release.get("assigned_canonicality") not in ("A", "B"):
        raise QueueValidationError(
            "%s.assigned_canonicality: must be 'A' or 'B'"
            % where)


def validate_entry(entry, where="entry"):
    if not isinstance(entry, dict):
        raise QueueValidationError("%s: not an object" % where)
    if not _nonblank(entry.get("queue_id")):
        raise QueueValidationError("%s.queue_id: blank" % where)
    if not _nonblank(entry.get("locator")):
        raise QueueValidationError("%s.locator: blank" % where)
    if not _is_tz_iso(entry.get("discovered_at")):
        raise QueueValidationError(
            "%s.discovered_at: not TZ-aware ISO 8601" % where)
    if not isinstance(entry.get("discovery_context"), str):
        raise QueueValidationError(
            "%s.discovery_context: not a string" % where)
    if entry.get("reason") not in REASONS:
        raise QueueValidationError(
            "%s.reason: %r not in %s"
            % (where, entry.get("reason"), REASONS))
    ec = entry.get("exclusion_check")
    if not isinstance(ec, dict) or \
            ec.get("result") not in EXCLUSION_RESULTS:
        raise QueueValidationError(
            "%s.exclusion_check.result: invalid" % where)
    if ec["result"] != "CLEAR":
        raise QueueValidationError(
            "%s: only CLEAR targets may sit in the queue "
            "(EXCLUDED goes to the exclusion log; UNVERIFIABLE "
            "halts processing)" % where)
    if not _is_tz_iso(ec.get("checked_at")):
        raise QueueValidationError(
            "%s.exclusion_check.checked_at: not TZ-aware ISO"
            % where)
    state = entry.get("holding_state")
    if state not in HOLDING_STATES:
        raise QueueValidationError(
            "%s.holding_state: %r not in %s"
            % (where, state, HOLDING_STATES))
    if not isinstance(entry.get("pending_decision_target"), str):
        raise QueueValidationError(
            "%s.pending_decision_target: not a string" % where)
    if state == "RELEASED":
        validate_release(entry.get("release"),
                         where + ".release")
    elif entry.get("release") is not None:
        raise QueueValidationError(
            "%s.release: must be null unless RELEASED" % where)
    if state == "DROPPED":
        validate_drop(entry.get("drop"), where + ".drop")
    elif entry.get("drop") is not None:
        raise QueueValidationError(
            "%s.drop: must be null unless DROPPED (Q-02)" % where)


def validate_queue_payload(payload):
    """Strict whole-file validation (spec section 5 item 5)."""
    if not isinstance(payload, dict) or \
            not isinstance(payload.get("entries"), list):
        raise QueueCorruptError("queue payload shape invalid")
    seen_ids, seen_pending = set(), set()
    for i, entry in enumerate(payload["entries"]):
        try:
            validate_entry(entry, "entries[%d]" % i)
        except QueueValidationError as exc:
            raise QueueCorruptError(str(exc))
        if entry["queue_id"] in seen_ids:
            raise QueueCorruptError(
                "duplicate queue_id %s" % entry["queue_id"])
        seen_ids.add(entry["queue_id"])
        if entry["holding_state"] == "PENDING":
            if entry["locator"] in seen_pending:
                raise QueueCorruptError(
                    "duplicate PENDING locator %s"
                    % entry["locator"])
            seen_pending.add(entry["locator"])
    return payload


class PendingQueue:
    """The reception queue + exclusion log in one directory."""

    # F057-04: bounded contention window for the exclusion-log
    # lock. The critical section is one line append + fsync
    # (milliseconds), so 10 s of polling is far beyond ordinary
    # contention; expiry means acquisition is treated as
    # definitively impossible and ingestion halts (Fail Closed).
    _LOCK_WAIT_SECONDS = 10.0
    _LOCK_POLL_SECONDS = 0.025

    def __init__(self, directory):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.queue_path = self.dir / "pending_queue.json"
        self.log_path = self.dir / "exclusion_log.jsonl"
        self.lock_path = self.dir / "pending_queue.lock"
        self._lock_fd = os.open(self.lock_path,
                                os.O_CREAT | os.O_RDWR, 0o644)
        # queue_id issuance follows the D3 discipline (monotonic
        # ULID, never reused) via the Phase 1 issuer.
        self._issuer = MonotonicULIDIssuer(
            ULIDRegistry(self.dir / "queue_id_registry"))
        # Strict startup validation (Fail Closed).
        self._load()

    # -------------------------------------------------- lock --

    def _locked(self):
        fcntl.flock(self._lock_fd, fcntl.LOCK_EX)
        return _Unlock(self._lock_fd)

    # -------------------------------------------------- load --

    def _load(self):
        if not self.queue_path.exists():
            return {"entries": []}
        try:
            payload = json.loads(
                self.queue_path.read_bytes().decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise QueueCorruptError(
                "queue file is not valid JSON: %s" % exc)
        except OSError as exc:
            raise QueueCorruptError(
                "queue file cannot be read: %s" % exc)
        return validate_queue_payload(payload)

    def entries(self):
        with self._locked():
            return self._load()["entries"]

    def find_pending(self, locator):
        for e in self.entries():
            if e["locator"] == locator and \
                    e["holding_state"] == "PENDING":
                return e
        return None

    # -------------------------------------------------- save --

    def _save(self, payload):
        """Atomic write + re-read confirmation (section 5
        items 1-2). Caller holds the lock."""
        validate_queue_payload(payload)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(self.dir), prefix="pending_queue.tmp-")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(json.dumps(payload, ensure_ascii=False,
                                   indent=1).encode("utf-8"))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_name, self.queue_path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        dfd = os.open(self.dir, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
        # Re-read confirmation: the change counts as complete
        # only when the persisted file parses strictly and
        # reflects the intended payload.
        confirmed = self._load()
        if confirmed != payload:
            raise QueueHaltError(
                "queue write could not be confirmed on re-read")

    def _mutate(self, fn):
        with self._locked():
            payload = self._load()
            result = fn(payload)
            self._save(payload)
            return result

    # --------------------------------------------------- API --

    def enqueue(self, locator, discovered_at, discovery_context,
                reason, exclusion_check, pending_decision_target):
        """Add a PENDING entry. EXCLUDED never reaches here
        (see record_exclusion); UNVERIFIABLE halts (spec 3.1).
        Re-discovery of a PENDING locator is idempotent
        (spec 3.3)."""
        result = exclusion_check.get("result")
        if result == "EXCLUDED":
            raise QueueValidationError(
                "EXCLUDED targets never enter the queue; record "
                "them in the exclusion log instead (Q-01)")
        if result == "UNVERIFIABLE":
            raise QueueHaltError(
                "exclusion check UNVERIFIABLE for %s: processing "
                "stops before any holding decision" % locator)

        def fn(payload):
            for e in payload["entries"]:
                if e["locator"] == locator and \
                        e["holding_state"] == "PENDING":
                    return e  # idempotent re-discovery
            entry = {
                "queue_id": self._issuer.issue(),
                "locator": locator,
                "discovered_at": discovered_at,
                "discovery_context": discovery_context,
                "reason": reason,
                "exclusion_check": exclusion_check,
                "holding_state": "PENDING",
                "pending_decision_target":
                    pending_decision_target,
                "release": None,
                "drop": None,
            }
            validate_entry(entry)
            payload["entries"].append(entry)
            return entry
        return self._mutate(fn)

    def release(self, queue_id, release):
        validate_release(release)

        def fn(payload):
            for e in payload["entries"]:
                if e["queue_id"] == queue_id:
                    if e["holding_state"] != "PENDING":
                        raise QueueValidationError(
                            "entry %s is %s; only PENDING can "
                            "be released"
                            % (queue_id, e["holding_state"]))
                    e["holding_state"] = "RELEASED"
                    e["release"] = release
                    validate_entry(e)
                    return e
            raise QueueValidationError(
                "no queue entry %s" % queue_id)
        return self._mutate(fn)

    def drop(self, queue_id, drop):
        validate_drop(drop)

        def fn(payload):
            for e in payload["entries"]:
                if e["queue_id"] == queue_id:
                    if e["holding_state"] != "PENDING":
                        raise QueueValidationError(
                            "entry %s is %s; only PENDING can "
                            "be dropped"
                            % (queue_id, e["holding_state"]))
                    e["holding_state"] = "DROPPED"
                    e["drop"] = drop
                    validate_entry(e)
                    return e
            raise QueueValidationError(
                "no queue entry %s" % queue_id)
        return self._mutate(fn)

    # ------------------------------------------ exclusion log --

    def record_exclusion(self, locator, excluded_at,
                         declaration_locator, discovery_context,
                         recorded_by):
        """Append ONE line to the exclusion log (spec section
        4). Append + file fsync are one unit under the shared
        flock; first creation also fsyncs the parent directory
        (Q022-01). Any failure raises QueueHaltError: the
        ingestion as a whole must stop.

        F057-04 (design-review): lock acquisition
        distinguishes ORDINARY CONTENTION from persistence
        failure. The critical section is short (one line append
        + fsync), so a non-blocking failure is retried with a
        short poll for a bounded window; contention by another
        live holder resolves itself and the append proceeds.
        QueueHaltError is raised only when acquisition is
        definitively impossible: a non-contention OSError, or
        the bounded window expiring (a holder that never
        releases is indistinguishable from a wedged writer, and
        ingestion must not proceed without the exclusion being
        recorded)."""
        line = json.dumps({
            "locator": locator,
            "excluded_at": excluded_at,
            "declaration_locator": declaration_locator,
            "discovery_context": discovery_context,
            "recorded_by": recorded_by,
        }, ensure_ascii=False) + "\n"
        self._acquire_exclusion_lock()
        try:
            first_creation = not self.log_path.exists()
            fd = os.open(self.log_path,
                         os.O_CREAT | os.O_APPEND | os.O_WRONLY,
                         0o644)
            try:
                os.write(fd, line.encode("utf-8"))
                os.fsync(fd)
            finally:
                os.close(fd)
            if first_creation:
                dfd = os.open(self.dir, os.O_RDONLY)
                try:
                    os.fsync(dfd)
                finally:
                    os.close(dfd)
        except OSError as exc:
            raise QueueHaltError(
                "exclusion log append failed; ingestion halts: "
                "%s" % exc)
        finally:
            fcntl.flock(self._lock_fd, fcntl.LOCK_UN)

    def _acquire_exclusion_lock(self):
        """Bounded-retry flock for record_exclusion (F057-04).

        Polls LOCK_EX|LOCK_NB every _LOCK_POLL_SECONDS until
        _LOCK_WAIT_SECONDS have elapsed. BlockingIOError
        (EAGAIN: another live holder) is contention and is
        retried; any other OSError is a definitive failure and
        halts immediately."""
        deadline = time.monotonic() + self._LOCK_WAIT_SECONDS
        while True:
            try:
                fcntl.flock(self._lock_fd,
                            fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise QueueHaltError(
                        "exclusion log lock still contended "
                        "after %.1f s; treating acquisition as "
                        "impossible and halting ingestion"
                        % self._LOCK_WAIT_SECONDS)
                time.sleep(self._LOCK_POLL_SECONDS)
            except OSError as exc:
                raise QueueHaltError(
                    "exclusion log lock unavailable; treating "
                    "as a write failure and halting ingestion: "
                    "%s" % exc)

    def exclusion_log_entries(self):
        """Strict read of the exclusion log. A corrupt line is
        corruption: Fail Closed (spec section 4)."""
        if not self.log_path.exists():
            return []
        out = []
        text = self.log_path.read_bytes().decode("utf-8")
        for i, line in enumerate(text.splitlines()):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError as exc:
                raise QueueCorruptError(
                    "exclusion log line %d is not JSON: %s"
                    % (i + 1, exc))
            for field in ("locator", "excluded_at",
                          "declaration_locator",
                          "discovery_context", "recorded_by"):
                if not _nonblank(row.get(field)):
                    raise QueueCorruptError(
                        "exclusion log line %d: field %s "
                        "missing/blank" % (i + 1, field))
            out.append(row)
        return out

    def is_excluded(self, locator):
        return any(r["locator"] == locator
                   for r in self.exclusion_log_entries())


class _Unlock:
    def __init__(self, fd):
        self.fd = fd

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        fcntl.flock(self.fd, fcntl.LOCK_UN)
        return False
