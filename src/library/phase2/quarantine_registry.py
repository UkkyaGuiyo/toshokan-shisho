"""Phase 2 lab implementation: quarantine registry + the
librarian's all-paths access gate.

Implements quarantine_registry_spec.md (R017-02, QZ-01,
QZ-02, QZ-03, Q022-04, Q023-01, Q024-02) against synthetic
lab data:

  * Quarantine is an axis SEPARATE from record state
    (ACTIVE/MISSING/STALE). The registry is the canonical
    source; catalog display fields are not.
  * One entry per record_id. Re-adding the SAME declaration
    for a QUARANTINED/PROCESSING record is idempotent; a
    DIFFERENT declaration is a conflict and is refused
    (spec 5.5 item 1).
  * Persistence (spec 5.5): temp file -> content fsync ->
    atomic rename -> directory fsync, all updates serialized
    by flock, and a change counts as complete only after a
    re-read confirms it. Every load validates strictly; any
    violation is corruption and stops ALL librarian paths
    (Fail Closed, spec section 4).
  * Release ordering (QZ-02): handling=keep releases at the
    moment of the user's decision; handling=delete / redact
    stay PROCESSING (still fully blocked) until the processing
    completes and processing_completed_at is recorded.
  * original_version_disposition (Q023-01 / Q024-02):
    recorded explicitly on EVERY release (never omitted);
    KEEP is the default recorded when the decision does not
    specify; DELETE may be selected ONLY for handling=redact
    and requires original_disposition_decision_ref; for
    keep/delete the disposition must be KEEP with a null
    disposition decision ref.
  * QZ-01 write-failure semantics: quarantine is established
    only when the entry is written AND its persistence is
    confirmed. If the write fails, the discovering process
    must not pass the target to any access path: this module's
    LibrarianAccess enters a global halt (all paths raise
    FailClosedError) until a successful retry confirms the
    quarantine.
"""
import fcntl
import json
import os
import tempfile
from pathlib import Path

STATUSES = ("QUARANTINED", "PROCESSING", "RELEASED")
HANDLINGS = ("keep", "delete", "redact")


class QuarantineError(RuntimeError):
    pass


class QuarantineValidationError(QuarantineError):
    """A record or transition violates the spec's format."""


class QuarantineConflictError(QuarantineError):
    """A second, different declaration for an already
    quarantined record (spec 5.5 item 1)."""


class QuarantineCorruptError(QuarantineError):
    """The persisted registry fails strict validation."""


class FailClosedError(QuarantineError):
    """All librarian access paths stop."""


class NotAvailableError(QuarantineError):
    """The record exists but must not be served on this path
    (quarantined / processing / deleted). Raised without
    naming anything the declaration forbids naming."""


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


def validate_release(release, where="release"):
    """The release object incl. the Q023-01/Q024-02
    disposition rules."""
    if not isinstance(release, dict):
        raise QuarantineValidationError("%s: not an object"
                                        % where)
    if not _is_tz_iso(release.get("decided_at")):
        raise QuarantineValidationError(
            "%s.decided_at: not TZ-aware ISO 8601" % where)
    if not _nonblank(release.get("decision_ref")):
        raise QuarantineValidationError(
            "%s.decision_ref: required (release is only on "
            "the user's recorded decision)" % where)
    handling = release.get("handling")
    if handling not in HANDLINGS:
        raise QuarantineValidationError(
            "%s.handling: %r not in %s"
            % (where, handling, HANDLINGS))
    completed = release.get("processing_completed_at")
    if completed is not None and not _is_tz_iso(completed):
        raise QuarantineValidationError(
            "%s.processing_completed_at: not TZ-aware ISO "
            "8601" % where)
    # original_version_disposition: ALWAYS present (Q023-01).
    if "original_version_disposition" not in release:
        raise QuarantineValidationError(
            "%s.original_version_disposition: must be recorded "
            "explicitly, never omitted (Q023-01)" % where)
    disp = release["original_version_disposition"]
    if disp not in ("KEEP", "DELETE"):
        raise QuarantineValidationError(
            "%s.original_version_disposition: %r invalid"
            % (where, disp))
    disp_ref = release.get("original_disposition_decision_ref")
    if disp == "DELETE":
        if handling != "redact":
            raise QuarantineValidationError(
                "%s: DELETE disposition may be selected only "
                "for handling=redact (Q024-02)" % where)
        if not _nonblank(disp_ref):
            raise QuarantineValidationError(
                "%s.original_disposition_decision_ref: "
                "required when disposition is DELETE "
                "(Q023-01)" % where)
    else:  # KEEP
        if disp_ref is not None:
            raise QuarantineValidationError(
                "%s.original_disposition_decision_ref: must "
                "be null when disposition is KEEP (Q024-02)"
                % where)


def validate_entry(entry, where="entry"):
    if not isinstance(entry, dict):
        raise QuarantineValidationError("%s: not an object"
                                        % where)
    if not _nonblank(entry.get("record_id")):
        raise QuarantineValidationError("%s.record_id: blank"
                                        % where)
    if not _is_tz_iso(entry.get("quarantined_at")):
        raise QuarantineValidationError(
            "%s.quarantined_at: not TZ-aware ISO 8601" % where)
    if not _nonblank(entry.get("declaration_locator")):
        raise QuarantineValidationError(
            "%s.declaration_locator: blank" % where)
    if not isinstance(entry.get("declaration_summary"), str):
        raise QuarantineValidationError(
            "%s.declaration_summary: not a string" % where)
    if not _nonblank(entry.get("discovered_by")):
        raise QuarantineValidationError(
            "%s.discovered_by: blank" % where)
    status = entry.get("status")
    if status not in STATUSES:
        raise QuarantineValidationError(
            "%s.status: %r not in %s" % (where, status, STATUSES))
    release = entry.get("release")
    if status == "QUARANTINED":
        if release is not None:
            raise QuarantineValidationError(
                "%s.release: must be null while QUARANTINED"
                % where)
    else:
        validate_release(release, where + ".release")
        if status == "RELEASED" and \
                release["handling"] in ("delete", "redact") and \
                release.get("processing_completed_at") is None:
            raise QuarantineValidationError(
                "%s: handling=%s cannot be RELEASED before "
                "processing completes (QZ-02)"
                % (where, release["handling"]))
        if status == "PROCESSING" and \
                release["handling"] == "keep":
            raise QuarantineValidationError(
                "%s: handling=keep releases immediately; "
                "PROCESSING is not a valid state for it (QZ-02)"
                % where)


def validate_payload(payload):
    if not isinstance(payload, dict) or \
            not isinstance(payload.get("entries"), list):
        raise QuarantineCorruptError("registry payload shape "
                                     "invalid")
    seen = set()
    for i, entry in enumerate(payload["entries"]):
        try:
            validate_entry(entry, "entries[%d]" % i)
        except QuarantineValidationError as exc:
            raise QuarantineCorruptError(str(exc))
        if entry["record_id"] in seen:
            raise QuarantineCorruptError(
                "duplicate entry for record_id %s"
                % entry["record_id"])
        seen.add(entry["record_id"])
    return payload


class QuarantineRegistry:
    def __init__(self, directory):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / "quarantine_registry.json"
        self.lock_path = self.dir / "quarantine_registry.lock"
        self._lock_fd = os.open(self.lock_path,
                                os.O_CREAT | os.O_RDWR, 0o644)
        self._load()  # strict startup validation

    def _locked(self):
        fcntl.flock(self._lock_fd, fcntl.LOCK_EX)
        return _Unlock(self._lock_fd)

    def _load(self):
        if not self.path.exists():
            return {"entries": []}
        try:
            payload = json.loads(
                self.path.read_bytes().decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise QuarantineCorruptError(
                "registry file is not valid JSON: %s" % exc)
        except OSError as exc:
            raise QuarantineCorruptError(
                "registry file cannot be read: %s" % exc)
        return validate_payload(payload)

    def _save(self, payload):
        validate_payload(payload)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(self.dir), prefix="quarantine_registry.tmp-")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(json.dumps(payload, ensure_ascii=False,
                                   indent=1).encode("utf-8"))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_name, self.path)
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
        if self._load() != payload:
            raise FailClosedError(
                "registry write could not be confirmed on "
                "re-read; quarantine is NOT established")

    def _mutate(self, fn):
        with self._locked():
            payload = self._load()
            result = fn(payload)
            self._save(payload)
            return result

    def get(self, record_id):
        with self._locked():
            for e in self._load()["entries"]:
                if e["record_id"] == record_id:
                    return e
        return None

    def status_of(self, record_id):
        entry = self.get(record_id)
        return None if entry is None else entry["status"]

    # --------------------------------------------------- API --

    def add(self, record_id, quarantined_at, declaration_locator,
            declaration_summary, discovered_by):
        """Immediate quarantine on post-hoc discovery of an
        exclusion declaration (spec section 3 / 5.7.1)."""
        def fn(payload):
            for e in payload["entries"]:
                if e["record_id"] == record_id:
                    if e["status"] in ("QUARANTINED",
                                       "PROCESSING"):
                        if e["declaration_locator"] == \
                                declaration_locator:
                            return e  # idempotent re-discovery
                        raise QuarantineConflictError(
                            "record %s already quarantined "
                            "under a different declaration (%s "
                            "vs %s); conflict reported, entry "
                            "unchanged"
                            % (record_id,
                               e["declaration_locator"],
                               declaration_locator))
                    raise QuarantineConflictError(
                        "record %s has a RELEASED entry; a new "
                        "quarantine episode is not silently "
                        "merged into its history"
                        % record_id)
            entry = {
                "record_id": record_id,
                "quarantined_at": quarantined_at,
                "declaration_locator": declaration_locator,
                "declaration_summary": declaration_summary,
                "discovered_by": discovered_by,
                "status": "QUARANTINED",
                "release": None,
            }
            validate_entry(entry)
            payload["entries"].append(entry)
            return entry
        return self._mutate(fn)

    def decide(self, record_id, decided_at, decision_ref,
               handling, original_version_disposition=None,
               original_disposition_decision_ref=None):
        """Record the user's decision (spec section 3).
        keep -> RELEASED immediately. delete/redact ->
        PROCESSING until complete_processing(). The
        disposition defaults to an EXPLICITLY RECORDED KEEP
        when unspecified (Q023-01)."""
        if original_version_disposition is None:
            original_version_disposition = "KEEP"
        release = {
            "decided_at": decided_at,
            "decision_ref": decision_ref,
            "handling": handling,
            "processing_completed_at": None,
            "original_version_disposition":
                original_version_disposition,
            "original_disposition_decision_ref":
                original_disposition_decision_ref,
        }
        validate_release(release)

        def fn(payload):
            for e in payload["entries"]:
                if e["record_id"] == record_id:
                    if e["status"] != "QUARANTINED":
                        raise QuarantineValidationError(
                            "record %s is %s; a decision can "
                            "only be recorded while QUARANTINED"
                            % (record_id, e["status"]))
                    e["release"] = release
                    e["status"] = "RELEASED" if \
                        handling == "keep" else "PROCESSING"
                    validate_entry(e)
                    return e
            raise QuarantineValidationError(
                "no quarantine entry for %s" % record_id)
        return self._mutate(fn)

    def complete_processing(self, record_id, completed_at):
        """Mark delete/redact processing complete -> RELEASED
        (QZ-02). Only after this may a redacted body be
        served, or an original version be deleted under a
        DELETE disposition (spec 5.6 item 5)."""
        if not _is_tz_iso(completed_at):
            raise QuarantineValidationError(
                "completed_at: not TZ-aware ISO 8601")

        def fn(payload):
            for e in payload["entries"]:
                if e["record_id"] == record_id:
                    if e["status"] != "PROCESSING":
                        raise QuarantineValidationError(
                            "record %s is %s; only PROCESSING "
                            "can complete"
                            % (record_id, e["status"]))
                    e["release"]["processing_completed_at"] = \
                        completed_at
                    e["status"] = "RELEASED"
                    validate_entry(e)
                    return e
            raise QuarantineValidationError(
                "no quarantine entry for %s" % record_id)
        return self._mutate(fn)


class LibrarianAccess:
    """The librarian's four access paths (spec section 4),
    each gated on the quarantine registry, over a synthetic
    in-memory catalog: {record_id: {"title": str,
    "body": str, "redacted_body": str|None,
    "state": str}}.

    Fail Closed: if the registry cannot be read or fails
    validation, EVERY path raises FailClosedError. If a
    quarantine write has failed (QZ-01), `halted` is set and
    every path raises until a successful retry clears it.
    """

    def __init__(self, registry, catalog):
        self.registry = registry
        self.catalog = catalog
        self.halted = False
        self.halt_reason = None

    # --------------------------------------------- QZ-01 --

    def quarantine_discovered(self, record_id, **add_kwargs):
        """The discovering clerk's entry point. Returns True
        only when the quarantine is written AND confirmed.
        On failure: global halt (QZ-01 item 2 -- this lab
        facade cannot guarantee per-record blocking across
        processes, so it stops the whole access surface,
        which is the spec's required fallback)."""
        try:
            self.registry.add(record_id, **add_kwargs)
        except Exception as exc:
            self.halted = True
            self.halt_reason = "quarantine write failed for " \
                "%s: %s" % (record_id, exc)
            return False
        self.halted = False
        self.halt_reason = None
        return True

    # ---------------------------------------------- gate --

    def _gate(self):
        if self.halted:
            raise FailClosedError(
                "access halted (QZ-01): %s" % self.halt_reason)
        # Fresh strict read on every path: corruption stops
        # everything (spec section 4, Fail Closed).
        try:
            payload = self.registry._load()
        except QuarantineCorruptError as exc:
            raise FailClosedError(
                "quarantine registry unreadable/corrupt; all "
                "paths stop: %s" % exc)
        return {e["record_id"]: e for e in payload["entries"]}

    @staticmethod
    def _blocked(entry):
        return entry is not None and \
            entry["status"] in ("QUARANTINED", "PROCESSING")

    # ---------------------------------------------- paths --

    def search(self, query):
        entries = self._gate()
        return [rid for rid, rec in self.catalog.items()
                if query in rec["title"]
                and not self._blocked(entries.get(rid))]

    def candidates(self, query):
        entries = self._gate()
        return [{"record_id": rid,
                 "excerpt": self.catalog[rid]["title"]}
                for rid in self.search(query)
                if not self._blocked(entries.get(rid))]

    def fetch_body(self, record_id):
        entries = self._gate()
        entry = entries.get(record_id)
        if self._blocked(entry):
            raise NotAvailableError(
                "record is not available on this path")
        rec = self.catalog.get(record_id)
        if rec is None:
            raise NotAvailableError("no such record")
        if entry is not None and entry["status"] == "RELEASED":
            handling = entry["release"]["handling"]
            if handling == "delete":
                raise NotAvailableError(
                    "record was deleted under the user's "
                    "decision; RELEASED here is history only")
            if handling == "redact":
                # Only the verified redacted version may be
                # served (spec 5.6 item 4).
                if rec.get("redacted_body") is None:
                    raise NotAvailableError(
                        "no verified redacted version exists")
                return rec["redacted_body"]
        return rec["body"]

    def diagnostics(self):
        entries = self._gate()
        visible = [rid for rid in self.catalog
                   if not self._blocked(entries.get(rid))]
        return {"visible_count": len(visible),
                "record_ids": visible}


class _Unlock:
    def __init__(self, fd):
        self.fd = fd

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        fcntl.flock(self.fd, fcntl.LOCK_UN)
        return False
