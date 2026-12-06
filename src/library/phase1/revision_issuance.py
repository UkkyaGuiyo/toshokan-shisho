"""D4: stored revision integer issuance.

design-review, decision D4 (ACCEPT_WITH_CONDITIONS):
  * Per-record monotonic integers for STORED bodies only.
  * First stored version is 1; each new version is last issued + 1.
  * Issuance is exclusive: a lock (flock + atomic state write)
    prevents duplicate issuance for the same record even from
    concurrent issuers.
  * Gaps left by failed operations are allowed; no rollback.
  * A deleted record's revisions are never reused: the last issued
    value survives deletion as a tombstone.
  * in_place bodies never use this counter; their versions are
    identified by the parent_revision SHA-256 + checked_at pair.

F020-04 contract (design-review audit, her recommendation
adopted): deletion is TERMINAL. Once a record is marked deleted,
issue() for that record refuses with DeletedRecordError -- there is
no path by which a deleted record silently resumes issuance. Phase 1
deliberately provides NO re-registration / resurrection API: if a
future phase ever needs one, it must be a separate, explicit API
with its own audit, never a side effect of issue().

F019-04 hardening (design-review audit):
  * First initialization is distinguished from state loss by an
    initialized-marker file. If the marker exists but the state file
    is gone, the issuer FAILS CLOSED (StateLostError): it never
    silently restarts a record's counter at 1, which would reissue
    revision numbers that are already in use.
  * A corrupt or wrongly shaped state file fails closed too
    (StateCorruptedError); the state format is strictly validated on
    every read.
  * Initialization itself runs under the same flock as issuance, so
    parallel first-initialization cannot race on the temp file.
  * Writes fsync the parent directory after os.replace, so the
    rename itself is durable, not just the file body.

F020-01 redesign (design-review audit): exactly as in
ulid_issuance.py -- an append-only hash-chained issuance JOURNAL
beside the snapshot, a recovery ANCHOR outside the state directory
recording the high-water mark, generation-identified backups that
are fully validated before restore, and a restore() that refuses
to overwrite existing state, refuses a foreign registry, and
refuses any backup older than the anchor's high-water mark. An old
backup can therefore never roll a record's counter back and
reissue a used revision. Residual limit: losing the anchor
TOGETHER with the whole state directory is indistinguishable from
a brand-new issuer (see OPEN_ISSUES).

F021 hardening (design-review audit): mirrors ulid_issuance.
  * F021-01: the anchor check verifies the HISTORY TIP at the
    anchor's seq (equal seq requires an identical tip); the anchor
    is never auto-advanced from a journal that fails the check.
  * F021-02: restore() re-verifies every target fact (state-file
    presence, marker content, live journal consistency, anchor
    registry_id / seq / tip against the backup history) AFTER
    acquiring the target directory lock; pre-lock checks decide no
    restore permission.
  * F021-03: backup markers are content-validated; an anchor_path
    inside the state directory is rejected (ValueError); a backup
    generation at the anchor's seq with a different tip is refused.
  * F021-04: issue()/mark_deleted() require a non-blank string
    record_id and raise ValueError BEFORE any journal append,
    leaving the journal byte-identical. Journal replay enforces
    the same contract: a journaled record_id the API would have
    rejected (non-string or blank) is corruption, Fail Closed --
    the journal is written only through this API, so a deviation
    means tampering or a defect, and stopping is the safe reading.

F022 hardening (design-review audit): mirrors ulid_issuance.
  * F022-01: the verified-state cache key covers the anchor's
    FULL identity -- registry_id, seq AND tip; a changed anchor
    identity forces full verification, an inconsistent anchor is
    never auto-repaired or overwritten.
  * F022-02: last_issued() / is_deleted() / history() serve ONLY
    journal-verified state, loaded under the flock through
    _load_locked(); a forged snapshot value (e.g. last_issued
    rewritten to 42 against a journal that proves 1) raises
    StateCorruptedError instead of being served. This matters
    beyond this module: revision values pin partial records'
    parent versions, so serving an unproven counter would poison
    the catalog's version references.
  * F022-03: restore() reads each backup component ONCE into
    memory, validates those exact bytes, restores from them, and
    commits staged-with-rollback: a failure mid-commit restores
    the target (and anchor) to its exact pre-restore bytes.

F023 hardening (design-review audit): mirrors ulid_issuance.
  * F023-01: the initialized marker is content-validated on the
    NORMAL load path (_load_locked): strict shape plus a
    registry_id cross-check against the journal. Marker handling
    is specified for every directory state -- absent with no
    state file / journal / anchor = never initialized; present
    with the state file gone = StateLostError; foreign or
    malformed content = StateCorruptedError, never repaired.
    Absent while a state file and journal exist is the one
    repairable case: the journal is the primary witness (its
    init event carries the registry_id), a crash during first
    initialization leaves exactly this state, and the marker is
    recreated naming the journal-proven registry_id ONLY after
    the full verification (chain, snapshot prefix, anchor
    (seq, tip) point) has passed -- so the recreation cannot
    launder a rollback. The marker's file identity is part of
    the verified-state cache key.
  * F023-02: the cache key identifies journal, snapshot and
    marker by (st_dev, st_ino, st_size, st_mtime_ns, st_ctime_ns,
    SHA-256 of the bytes). Stat fields alone are not an identity
    (her repro: one hash character changed in the journal, size
    kept, mtime_ns restored -- the old key matched); the content
    hash is the ground truth, at the cost of one streaming
    SHA-256 per state file per key computation, strictly cheaper
    than the full journal replay the cache avoids.
  * F023-03: create_backup() is exclusive and atomic per
    destination: the set is built in a dedicated staging
    directory, fsynced, verified as written, and published under
    a per-destination flock by renaming the staging directory
    onto the destination path -- never a mixture of generations.
    A verified published set of the same registry with a higher
    generation is never rolled back (publish refused,
    StateRestoreError). restore() reads the published set under
    the same lock. Success is reported only after the verified
    publish.

F024 hardening (design-review audit): mirrors ulid_issuance.
  * F024-01: an INITIALIZED state whose recovery anchor is
    missing is StateLostError -- the anchor is NEVER rebuilt
    from the local journal (the pre-F024 adoption rebuilt it,
    laundering a rollback: delete the anchor, roll the journal
    back, and the old counters were adopted as latest and
    re-witnessed). Marker repair is permitted ONLY when the
    anchor exists and its (seq, tip) matches exactly. A crashed
    FIRST initialization is distinguished by an
    initialization-intent record persisted OUTSIDE the state
    directory (alongside the anchor) BEFORE the first state file
    is written and cleared when initialization completes;
    recovery is allowed only while the intent exists, names the
    journal's registry, and the journal holds nothing past the
    init event. Once initialization has completed, anchor loss
    is always StateLostError and recovery requires HUMAN
    CONFIRMATION (operator procedure in ulid_issuance's module
    docstring; deliberately not automated).
  * F024-02: backups are published as IMMUTABLE GENERATION
    DIRECTORIES under the backup root, each built in staging,
    fully verified, and published by atomically updating a
    CURRENT pointer (temp file + rename) as the FINAL step.
    Publishing never deletes or moves old generations; a crash
    at any publication step leaves the previous generation
    reachable through CURRENT and restorable. restore() reads
    exactly the generation CURRENT names, under the destination
    lock. Pruning old generations is a separate explicit
    operation, never part of create_backup.

F025 hardening (design-review audit): mirrors ulid_issuance.
  * F025-01: the initialization-intent mechanism (F024-01) is
    REMOVED. Her repro forged it: rollback to genesis + deleted
    anchor + a retro-fitted formally valid intent had the old
    history adopted as a fresh initialization, and an intent's
    authenticity cannot be proven inside this threat model. No
    state with journal or marker evidence but no anchor is
    auto-recovered now, a crashed first initialization included:
    StateLostError (journal-only partial state under a live
    anchor: StateCorruptedError), recovery only through the
    documented human-confirmation procedure. A stray F024-era
    intent file is inert -- never read, consulted or deleted.
  * F025-02: CURRENT alone no longer proves backup freshness.
    Publication maintains a HIGH-WATER RECORD outside the
    backup root (sibling file "<root-name>.published-high-
    water.json"): registry_id, highest published generation
    number, and that generation's journal seq + tip, updated
    atomically during publication (generation placed, witness
    updated, CURRENT flipped last). CURRENT missing while
    generations or the record remain, or the record missing
    while generations exist, is StateLostError; CURRENT naming
    a generation other than the witnessed one, or a generation
    whose meta disagrees with the record, is
    StateCorruptedError -- Fail Closed, no auto-repair.
    create_backup takes the next generation number from the
    record and verifies the witness before publishing;
    restore() verifies it before reading, so a rolled-back
    CURRENT is refused even into a fresh destination.
  * F025-03: directory creation on the persistence paths is
    itself persisted via _mkdir_persisted() (fsync of every
    newly created level's parent): state directory, backup
    root and its parent chain, restore destination. Previously
    a fresh backup root's entry in its parent was never fsynced
    on the success path.
  * F026-01: CURRENT and the high-water witness could still
    be rolled back TOGETHER (the two files agree with each
    other at the old point, and the surviving newer
    generation directory was dismissed as residue), so the
    rolled-back pair was accepted by restore and by an
    old-state create_backup. Publication is reordered --
    witness claims the new generation (number + the staged
    set's journal seq/tip) BEFORE the rename to the final
    generation name, CURRENT last -- and verification (on
    create_backup and restore alike) treats the generation
    directories themselves as evidence: any final-named
    generation beyond the witness is a contradiction
    (StateCorruptedError, never residue, never adopted);
    CURRENT != witness is likewise Fail Closed; the published
    generation is usable exactly when CURRENT == witness,
    its meta matches, and no final-named generation exceeds
    the witness. Staging-named residue is reported
    (last_backup_residue / backup_residue), never deleted
    automatically. Recovery from a contradiction state is
    the human procedure documented in ulid_issuance's module
    docstring (F026 section), deliberately not automated.
    Residual limit (OPEN_ISSUES item 35, corrected): the
    guarantee holds while at least the generation
    directories themselves survive as evidence; a rollback
    that also removes or renumbers them consistently is
    indistinguishable. Mirrors ulid_issuance.
  * [SUPERSEDED as a description of current behavior
    (F030-06): the st_dev guard described in the
    next bullet was REMOVED by F028-01; retained as
    the record of the F027 round only.]
    F027-01: if the backup root itself is a mount point on
    a different filesystem than its parent, the publication
    rename (staging beside the root -> final generation
    name inside the root) fails with EXDEV -- after the
    high-water witness update, wedging the root in a Fail
    Closed contradiction with no published generation (her
    repro, both issuers). Her option A is adopted, mirroring
    ulid_issuance: the root is created via
    _mkdir_persisted() and _check_backup_filesystem()
    compares the st_dev of the root with the st_dev of its
    parent (the rename's two endpoints) BEFORE anything is
    written -- in create_backup before the snapshot, and
    again inside _publish_generation_locked() immediately
    before the witness update. A mismatch raises
    StateRestoreError with the destination untouched and
    the call retryable against a same-filesystem
    destination. Rename audit: every other os.replace in
    this module moves a file within one directory (the
    atomic writers' temp files, restore's in-target commit
    staging), so the publication rename is the only
    cross-directory rename here too.
  * F028-01: st_dev equality does not prove renameability
    (rename(2): crossing a MOUNT POINT fails with EXDEV
    even on the same filesystem, e.g. a bind mount), so
    the F027 guard passes exactly the configuration that
    then wedges at the rename (her review R28 finding). Her
    option B replaces option A, mirroring ulid_issuance:
    staging is built INSIDE the backup root
    (backup_dir/.backup-stage-*), publication renames it
    to its final generation name within the same
    directory via a dir_fd-relative rename, and
    _probe_backup_rename() proves that operation under
    the destination lock BEFORE the witness update --
    any failure refuses with the destination untouched
    and retryable. In the configurations her table
    listed as "refuse before the witness update",
    publication now SUCCEEDS (the wedge cannot form);
    refusal remains for a rename path that proves
    unperformable at all. _check_backup_filesystem() is
    removed with both call sites. Residue scope follows
    the staging: _backup_residue_names reports
    root-internal ".backup-stage-*" / ".backup-probe-*"
    entries AND the legacy pre-F028 sibling form; the
    generation scan fullmatches generation-NNNNNN only,
    so root-internal staging/probe entries are never
    mistaken for generations. The root is fsynced for
    the staging entry's creation and for the rename.
    After this change no rename in this module crosses
    a mount point (F029 wording correction: the F028
    text said "a directory boundary at all", which was
    over-broad -- restore's commit rename moves files
    from its code-created staging subdirectory into the
    target directory, a subdirectory and its parent on
    the same mount, with no EXDEV exposure). Mirrors
    ulid_issuance, whose module docstring carries the
    full text.
  * F029: a backup root is bound to its registry
    (pre-submission red-team finding, fixed in this
    round): _publish_generation_locked() runs
    _check_backup_root_binding() as its first act --
    before the probe and before any witness/CURRENT
    write -- refusing a root whose witness or CURRENT
    names a different registry (StateRestoreError,
    destination untouched). Mirrors ulid_issuance.

  * F030 (design-review full-surface audit;
    mirrors ulid_issuance, whose module docstring
    carries the full text): F030-01 restore()'s double
    read is eliminated -- _verify_current_witness(),
    _read_current() and _resolve_backup_set() are
    replaced by _load_published_set(), one pass that
    reads CURRENT, the witness and the four components
    exactly once and verifies THOSE bytes against the
    witness (registry_id, seq, tip); restore writes
    only those bytes. F030-02: all backup inputs go
    through one safe-read path (lstat nofollow -- a
    symlink, broken included, is an anomaly, never an
    absence; non-regular files refused before open, so
    a FIFO can never block; O_NOFOLLOW | O_NONBLOCK;
    fstat identity; size cap; mid-read change
    detection; generation directories are never links).
    F030-03: publication follows her recommended order
    (snapshot under the source lock, released;
    destination lock; binding + consistency on the
    single load; staging created inside the root only
    then; the same lock held through publication), so
    a foreign registry is refused before any of its
    bytes enter the owner's root, crash case included;
    residue liveness follows from the lock discipline.
    F030-04: backup meta is validated with strict
    types (generation exactly int -- bool and float
    rejected; created_at a timezone-aware ISO 8601
    string; journal_tip exactly 64 hex). F030-05: the
    root FD is opened once under the destination lock
    and the same descriptor serves probe, staging,
    reads, scans and the publication rename; the
    witness/CURRENT atomic writes remain path-based
    (single-directory renames; boundary in
    OPEN_ISSUES). F030-06: the F027 text describing
    the removed st_dev guard as current is marked
    SUPERSEDED where it stands. F030-07: red-team
    evidence packaged to her standard (see
    evidence_f030/).

  * F031 (pre-submission red-team gate on the F030
    bundle; findings F-RT-1 and F-RT-2 -- mirrors
    ulid_issuance, whose module docstring carries the
    full text; gate evidence in evidence_f031/gate/):
    (F-RT-2) publication claims only what it
    validated -- the validated staged meta must equal
    the publisher's meta field for field, and the
    high-water witness is written from the validated
    staged meta, never from the caller's argument;
    the pre-F031 code discarded the staged validation
    result and wrote the witness from the argument, so
    staged bytes swapped mid-publication were
    published under claims they did not match.
    (F-RT-1) no raw OSError escapes the backup
    load/publish paths: the load's scan stat and
    generation-directory open convert to
    StateCorruptedError, and the publication
    sequence's OS failures (staging build, witness
    write, placement rename, CURRENT write) convert
    to StateRestoreError. See _load_published_set and
    _publish_generation_locked.

  * F032 (pre-submission red-team gate on the F031
    bundle; findings F-RT2-01 and F-RT2-02 -- mirrors
    ulid_issuance, whose module docstring carries the
    full text; gate evidence in evidence_f032/gate/):
    (F-RT2-01, CRITICAL) the F031 comparison guarded
    the staged re-read, but the window after it --
    witness write, placement rename, CURRENT write --
    was unguarded, and swaps at the witness-hook and
    publish-hook seams published divergent bytes under
    a success return (created_at-only, full
    alternate-set, registry_id-only; both windows,
    both issuers). The publication-side form of the
    F022-03 invariant is now enforced: no byte a claim
    (witness / CURRENT / success return) describes may
    change between its verification and the claim's
    completion -- the placed generation is re-read and
    compared byte-for-byte against the validated
    staged bytes after the rename, before CURRENT
    flips; and the witness binds the generation's
    bytes (components_sha256, format
    issuance-backup-high-water/2), verified on every
    load, so an at-rest divergence (a created_at-only
    edit was previously undetectable) fails closed
    everywhere. (F-RT2-02, MEDIUM) the backup
    create/restore entry paths (entry directory
    creation, destination lock acquisition, restore
    target creation) are inside the taxonomy as
    StateRestoreError, and the coverage claim is
    stated exactly in _publish_generation_locked.
    See _publish_generation_locked,
    _load_published_set, _validate_high_water and
    _components_digest.

  * F-RT-8 (pre-submission red-team gate re-recheck on
    the F057 round; finding against phase2/stored_ingest,
    fixed here and there): the journal bound an issuance
    to (record_id, number) only, never to the BODY the
    number was issued for. A forged manifest entry at
    the next number made a genuine ingest burn that
    number (issued, then refused by the collision guard
    in the ingestor), and the burned journal record then
    satisfied the adoption check for the FORGED body --
    the same laundering shape a crash gap (issued, never
    placed; D4 allows the gap) leaves behind. issue()
    therefore accepts an optional body_sha256: when
    given, the issue event records WHICH body the number
    was issued for, and issue_binding() serves that
    binding from journal-verified replay only. Adoption
    in the ingestor must match the manifest entry's hash
    against this binding, not merely the number's
    existence. Compatibility: the parameter is optional
    and the journal field is present only when bound, so
    pre-F-RT-8 journals replay unchanged; their issue
    events are UNBOUND (issue_binding() returns None for
    them), and consumers needing body proof must treat
    an unbound issuance as NOT proven -- Fail Closed,
    never a silent match. There is no implicit migration
    or retro-binding of legacy events. Replay validates
    the field's shape when present (a malformed binding
    is corruption). The snapshot format is unchanged:
    bindings live only in the journal, the primary
    witness. (ulid_issuance is untouched: ULIDs are not
    issued for bodies and no adoption consumes them.)
"""
import fcntl
import hashlib
import json
import os
import re
import secrets
import stat
from datetime import datetime
from pathlib import Path

STATE_NAME = "revision_state.json"
LOCK_NAME = "revision_state.lock"
MARKER_NAME = "revision_state.initialized"
JOURNAL_NAME = "revision_state.journal.jsonl"
STATE_FORMAT = "revision-state/2"
ANCHOR_FORMAT = "issuance-anchor/1"
BACKUP_FORMAT = "issuance-backup/1"
BACKUP_META_NAME = "backup_meta.json"
ANCHOR_KIND = "revision-state"
CURRENT_NAME = "CURRENT"
GENERATION_PREFIX = "generation-"
HIGH_WATER_FORMAT = "issuance-backup-high-water/2"
HIGH_WATER_SUFFIX = ".published-high-water.json"


class StateLostError(RuntimeError):
    """State needed to prove issuance history is gone or rolled back.

    Fail Closed: issuance stops (UNAVAILABLE) rather than restart
    counters at 1.
    """


class StateCorruptedError(RuntimeError):
    """State, journal, anchor or backup does not match its format."""


class StateRestoreError(RuntimeError):
    """A restore was refused (would overwrite or roll back state)."""


class DeletedRecordError(RuntimeError):
    """issue() was asked for a revision for a deleted record.

    F020-04: deletion is terminal. There is no re-registration API
    in Phase 1 by design.
    """


def _fsync_dir(directory):
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _mkdir_persisted(path):
    """mkdir -p, then make the CREATION itself durable (F025-03).

    Writing and fsyncing files inside a directory does not
    persist the directory's own entry in its parent: after a
    power loss a freshly created directory can vanish while its
    contents were reported durable. For every level that did not
    exist before this call, fsync that level's parent (which
    persists the level's entry); a chain of new levels is
    persisted top-down, starting with the deepest pre-existing
    ancestor. An already-existing path costs nothing. Mirrors
    ulid_issuance.
    """
    path = Path(path)
    missing = []
    probe = path
    while not probe.exists():
        missing.append(probe)
        if probe.parent == probe:
            break
        probe = probe.parent
    path.mkdir(parents=True, exist_ok=True)
    for level in reversed(missing):
        _fsync_dir(level.parent)


def _write_file_atomic(directory, name, payload):
    tmp = Path(directory) / ("%s.tmp-%d" % (name, os.getpid()))
    with tmp.open("w", encoding="utf-8") as f:
        f.write(payload)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, Path(directory) / name)
    _fsync_dir(directory)


def _write_bytes_atomic(directory, name, payload):
    """Byte-exact sibling of _write_file_atomic (F022-03): restore
    writes and rollbacks move verified bytes, never re-encoded
    text, so what was verified is byte-for-byte what lands."""
    tmp = Path(directory) / ("%s.tmp-%d" % (name, os.getpid()))
    with tmp.open("wb") as f:
        f.write(payload)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, Path(directory) / name)
    _fsync_dir(directory)


def _probe_backup_rename(root_fd, backup_dir):
    """Prove a directory rename INSIDE the backup root is
    performable, before the witness is touched (F028-01).

    F030-05: the probe runs on the CALLER'S held root FD --
    the same descriptor the publication rename itself will
    use -- instead of opening the root path again. The
    pre-F030 probe opened the path, probed, closed, and the
    publication rename later re-opened the path: if the root
    directory was swapped between the two opens (her
    _witness_hook repro moved the root aside and created an
    empty directory at the same path), the probe had proven
    a DIFFERENT directory than the one the rename then
    targeted, and publication wedged. Holding one FD from
    the destination lock to the end of publication removes
    that gap for every operation this module performs
    through the descriptor (probe, staging, component
    reads, generation scan, publication rename).

    Creates a probe directory inside the root, renames it
    within the root through root_fd, fsyncs the root for the
    directory entries, and removes the probe. Any OSError
    raises StateRestoreError: an environment refusal, not
    corruption -- nothing has been written to the witness,
    CURRENT or any generation, so the destination is
    exactly as it was and the call is retryable once the
    environment is fixed.

    Why a probe and not a property check: F027-01 checked
    st_dev, which states device identity; F028-01 showed
    renameability is a property of the MOUNT topology, not
    the device. Publication no longer needs that question
    answered at all (staging lives inside the root, so its
    rename is same-directory by construction); the probe
    remains as the executable proof, at the point of no
    return, that the one operation publication is about to
    depend on actually works in this root.
    """
    token = "%d-%s" % (os.getpid(), secrets.token_hex(4))
    src_name = ".backup-probe-%s" % token
    dst_name = src_name + ".ok"
    try:
        try:
            os.mkdir(src_name, dir_fd=root_fd)
            os.fsync(root_fd)
            os.rename(src_name, dst_name,
                      src_dir_fd=root_fd, dst_dir_fd=root_fd)
            os.fsync(root_fd)
        except OSError as exc:
            raise StateRestoreError(
                "backup destination %s: a directory rename "
                "inside the backup root is not performable "
                "(%s); refusing BEFORE the high-water "
                "witness update, with the witness, CURRENT "
                "and every generation untouched -- fix the "
                "destination environment and retry "
                "(F028-01)" % (backup_dir, exc))
    finally:
        for name in (dst_name, src_name):
            try:
                os.rmdir(name, dir_fd=root_fd)
            except OSError:
                pass
        try:
            os.fsync(root_fd)
        except OSError:
            pass


# ---------------------------------------------------------------
# Safe single-read path for backup inputs (F030-02).
#
# Every byte restore() or create_backup() consumes from a
# backup root -- CURRENT, the high-water witness, and each
# generation component (journal, snapshot, marker, meta) --
# is obtained through _safe_read_bytes_at / _safe_read_bytes:
#
#   * the entry is lstat()ed WITHOUT following links first:
#     a symbolic link (including a BROKEN one, which
#     Path.exists() reports as absent) is an anomaly and
#     raises StateCorruptedError -- it is never treated as
#     "missing" and never followed;
#   * anything that is not a regular file (FIFO, directory,
#     device) is refused BEFORE opening, so a FIFO can never
#     block the reader waiting for a writer;
#   * the file is opened O_RDONLY | O_NOFOLLOW | O_NONBLOCK
#     and fstat()ed: the opened object must be the very
#     entry the lstat described (same dev/ino, regular);
#   * the bytes are read from that one descriptor, under a
#     size cap (BACKUP_MAX_FILE_BYTES);
#   * the descriptor is fstat()ed again after the read: a
#     size/mtime/ctime change during the read is
#     StateCorruptedError -- the bytes returned are never a
#     torn mixture of two versions.
#
# "Missing" (the entry genuinely does not exist) is the
# ONLY case reported as None, and only where the caller
# treats absence as meaningful (CURRENT / witness on a
# virgin root). Directories are opened through
# _open_dir_fd with the same discipline (lstat, symlink
# refused, O_DIRECTORY | O_NOFOLLOW, fstat identity), so a
# generation directory that is a symlink is refused too.
# ---------------------------------------------------------------

BACKUP_MAX_FILE_BYTES = 1 << 28


def _safe_read_bytes_at(dir_fd, name, source, max_bytes=None):
    """Read one backup input file relative to dir_fd, once,
    safely (F030-02). Returns its bytes, or None ONLY when
    the entry genuinely does not exist. Symlinks (broken
    included), non-regular files, oversize files and files
    that change during the read are StateCorruptedError.
    """
    if max_bytes is None:
        max_bytes = BACKUP_MAX_FILE_BYTES
    try:
        st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise StateCorruptedError(
            "%s: cannot stat backup input (%s)" % (source, exc))
    if stat.S_ISLNK(st.st_mode):
        raise StateCorruptedError(
            "%s: backup input is a symbolic link; a link is "
            "an anomaly here, never an absence and never "
            "followed (F030-02)" % source)
    if not stat.S_ISREG(st.st_mode):
        raise StateCorruptedError(
            "%s: backup input is not a regular file "
            "(mode %s); refusing before open so a FIFO or "
            "device can never block or feed the reader "
            "(F030-02)" % (source, oct(st.st_mode)))
    if st.st_size > max_bytes:
        raise StateCorruptedError(
            "%s: backup input is %d bytes, over the %d-byte "
            "cap (F030-02)" % (source, st.st_size, max_bytes))
    try:
        fd = os.open(name,
                     os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                     dir_fd=dir_fd)
    except FileNotFoundError:
        raise StateCorruptedError(
            "%s: backup input vanished between stat and open "
            "(F030-02)" % source)
    except OSError as exc:
        raise StateCorruptedError(
            "%s: cannot open backup input (%s)" % (source, exc))
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or \
                (fst.st_dev, fst.st_ino) != (st.st_dev, st.st_ino):
            raise StateCorruptedError(
                "%s: backup input changed between stat and "
                "open (F030-02)" % source)
        chunks = []
        total = 0
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise StateCorruptedError(
                    "%s: backup input exceeds the %d-byte "
                    "cap while being read (F030-02)"
                    % (source, max_bytes))
            chunks.append(chunk)
        after = os.fstat(fd)
        if total != fst.st_size or \
                (after.st_dev, after.st_ino, after.st_size,
                 after.st_mtime_ns, after.st_ctime_ns) != \
                (fst.st_dev, fst.st_ino, fst.st_size,
                 fst.st_mtime_ns, fst.st_ctime_ns):
            raise StateCorruptedError(
                "%s: backup input changed during the read; "
                "the bytes are not one version (F030-02)"
                % source)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _safe_read_bytes(path, source, max_bytes=None):
    """Path-based form of _safe_read_bytes_at (F030-02), for
    inputs that live OUTSIDE a held directory FD (the
    high-water witness, a sibling of the backup root). The
    parent directory is opened once and the file is read
    relative to it, so the final component gets the full
    nofollow discipline; a missing parent means the file is
    genuinely absent (None)."""
    path = Path(path)
    try:
        parent_fd = os.open(path.parent,
                            os.O_RDONLY | os.O_DIRECTORY)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise StateCorruptedError(
            "%s: cannot open the containing directory (%s)"
            % (source, exc))
    try:
        return _safe_read_bytes_at(parent_fd, path.name,
                                   source, max_bytes)
    finally:
        os.close(parent_fd)


def _open_dir_fd(path, source):
    """Open a directory as a held FD, refusing symlinks
    (F030-02/F030-05). Returns the fd, or None when the
    directory genuinely does not exist. A symlink in its
    place, a non-directory, or an entry that changes
    between lstat and open is StateCorruptedError."""
    path = Path(path)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise StateCorruptedError(
            "%s: cannot stat directory (%s)" % (source, exc))
    if stat.S_ISLNK(st.st_mode):
        raise StateCorruptedError(
            "%s: %s is a symbolic link; a backup directory "
            "is never a link (F030-02)" % (source, path))
    if not stat.S_ISDIR(st.st_mode):
        raise StateCorruptedError(
            "%s: %s is not a directory (F030-02)"
            % (source, path))
    try:
        fd = os.open(path,
                     os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        raise StateCorruptedError(
            "%s: directory %s vanished between stat and open "
            "(F030-02)" % (source, path))
    except OSError as exc:
        raise StateCorruptedError(
            "%s: cannot open directory %s (%s)"
            % (source, path, exc))
    fst = os.fstat(fd)
    if (fst.st_dev, fst.st_ino) != (st.st_dev, st.st_ino):
        os.close(fd)
        raise StateCorruptedError(
            "%s: directory %s changed between stat and open "
            "(F030-02)" % (source, path))
    return fd


def _event_hash(event_without_hash):
    blob = json.dumps(event_without_hash, ensure_ascii=False,
                      sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _file_identity(path):
    """Cache-key identity for one state file (F023-01/F023-02).

    Returns None if the file does not exist, else the tuple
    (st_dev, st_ino, st_size, st_mtime_ns, st_ctime_ns, sha256)
    over the file's stat and its exact bytes. The stat fields
    alone do NOT identify content: a same-size edit with mtime_ns
    restored keeps size and mtime_ns identical (her F023-02
    repro), and while ctime_ns cannot be set through utime, a
    privileged writer can reset it and some filesystems report
    coarse or virtualized timestamps -- so the content hash is
    the ground truth and the stat fields ride along as the
    minimum identification she required. Cost note: one
    streaming SHA-256 per file per key computation; at lab scale
    the state files are kilobytes, and even at larger scales this
    is strictly cheaper than the full journal replay the cache
    exists to avoid. A file that changes DURING the read yields a
    key that cannot match a previously stored one, so a race
    degrades to a spurious full verification, never to a false
    cache hit: a hit requires byte-identity with verified bytes.
    """
    try:
        st = os.stat(path)
    except OSError:
        return None
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            digest.update(chunk)
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns,
            st.st_ctime_ns, digest.hexdigest())


def _check_anchor_location(directory, anchor_path):
    """F021-03: the recovery anchor must live OUTSIDE the state
    directory; an anchor inside it would be lost together with the
    state it witnesses, so the configuration is rejected."""
    state_dir = Path(directory).resolve()
    anchor = Path(anchor_path).resolve()
    if anchor == state_dir or state_dir in anchor.parents:
        raise ValueError(
            "anchor_path %s resolves inside the state directory %s; "
            "the recovery anchor must live outside it (F021-03)"
            % (anchor_path, directory))


def _validate_marker(data, source):
    """Strict content validation of an initialized marker (F021-03).

    Shape: {"format": STATE_FORMAT, "state_file": STATE_NAME,
    "registry_id": non-empty str}.
    """
    if not isinstance(data, dict) or \
            set(data) != {"format", "state_file", "registry_id"}:
        raise StateCorruptedError(
            "%s: marker must be an object with exactly {format, "
            "state_file, registry_id}" % source)
    if data["format"] != STATE_FORMAT or \
            data["state_file"] != STATE_NAME:
        raise StateCorruptedError(
            "%s: marker format/state_file mismatch" % source)
    if not isinstance(data["registry_id"], str) or \
            not data["registry_id"]:
        raise StateCorruptedError(
            "%s: marker registry_id must be a non-empty string"
            % source)
    return data


def _read_marker_file(path, source):
    try:
        with path.open(encoding="utf-8") as f:
            data = json.load(f)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise StateCorruptedError(
            "%s: marker is not valid JSON (%s)" % (source, exc))
    return _validate_marker(data, source)


def _validate_record_id(record_id):
    """F021-04 API input contract: a non-blank string, checked
    BEFORE any journal append. Anything else raises ValueError and
    leaves the journal byte-identical."""
    if not isinstance(record_id, str) or not record_id.strip():
        raise ValueError(
            "record_id must be a non-blank string; rejected "
            "before any journal append (F021-04): %r"
            % (record_id,))
    return record_id


def _validate_records(records, source):
    if not isinstance(records, dict):
        raise StateCorruptedError("%s: records must be an object"
                                  % source)
    for record_id, entry in records.items():
        if not isinstance(record_id, str) or \
                not record_id.strip() or \
                not isinstance(entry, dict) or \
                set(entry) != {"last_issued", "deleted"}:
            raise StateCorruptedError(
                "%s: malformed entry for record %r" % (source, record_id))
        last = entry["last_issued"]
        if not isinstance(last, int) or isinstance(last, bool) or \
                last < 0:
            raise StateCorruptedError(
                "%s: last_issued for record %r must be an integer "
                ">= 0" % (source, record_id))
        if not isinstance(entry["deleted"], bool):
            raise StateCorruptedError(
                "%s: deleted for record %r must be a boolean"
                % (source, record_id))
    return records


def _validate_state(data, source):
    """Strict snapshot-format validation (F019-04/F020-01).

    Shape: {"format": "revision-state/2", "registry_id": str,
    "journal_seq": int, "journal_tip": sha256-hex,
    "records": {record_id: {"last_issued": int >= 0,
    "deleted": bool}}}.
    """
    if not isinstance(data, dict) or \
            set(data) != {"format", "registry_id", "journal_seq",
                          "journal_tip", "records"}:
        raise StateCorruptedError(
            "%s: state must be an object with exactly {format, "
            "registry_id, journal_seq, journal_tip, records}"
            % source)
    if data["format"] != STATE_FORMAT:
        raise StateCorruptedError(
            "%s: unknown state format %r" % (source, data["format"]))
    if not isinstance(data["registry_id"], str) or \
            not data["registry_id"]:
        raise StateCorruptedError(
            "%s: registry_id must be a non-empty string" % source)
    seq = data["journal_seq"]
    if not isinstance(seq, int) or isinstance(seq, bool) or seq < 0:
        raise StateCorruptedError(
            "%s: journal_seq must be an integer >= 0" % source)
    if not isinstance(data["journal_tip"], str) or \
            len(data["journal_tip"]) != 64:
        raise StateCorruptedError(
            "%s: journal_tip must be a SHA-256 hex string" % source)
    _validate_records(data["records"], source)
    return data


def _validate_anchor(data, source):
    if not isinstance(data, dict) or \
            set(data) != {"format", "kind", "registry_id", "seq",
                          "tip"}:
        raise StateCorruptedError(
            "%s: anchor must be an object with exactly {format, "
            "kind, registry_id, seq, tip}" % source)
    if data["format"] != ANCHOR_FORMAT or data["kind"] != ANCHOR_KIND:
        raise StateCorruptedError(
            "%s: not a %s anchor" % (source, ANCHOR_KIND))
    if not isinstance(data["registry_id"], str) or \
            not data["registry_id"]:
        raise StateCorruptedError(
            "%s: anchor registry_id must be a non-empty string"
            % source)
    seq = data["seq"]
    if not isinstance(seq, int) or isinstance(seq, bool) or seq < 0:
        raise StateCorruptedError(
            "%s: anchor seq must be an integer >= 0" % source)
    if not isinstance(data["tip"], str) or len(data["tip"]) != 64:
        raise StateCorruptedError(
            "%s: anchor tip must be a SHA-256 hex string" % source)
    return data


def _components_digest(components):
    """SHA-256 over a backup generation's four component
    byte strings (F032). Mirrors ulid_issuance: for each
    component name in sorted order, the name (UTF-8), a
    NUL separator, the byte length as an 8-byte big-endian
    integer, then the bytes. The publisher computes this
    over the VALIDATED staged bytes and binds it into the
    high-water witness (components_sha256);
    _load_published_set recomputes and compares it on
    every load -- this is what binds the meta's
    created_at, bound by nothing before F032, to the
    witness (gate finding F-RT2-01, stronger form).
    """
    digest = hashlib.sha256()
    for name in sorted(components):
        data = components[name]
        digest.update(name.encode("utf-8"))
        digest.update(b"\x00")
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
    return digest.hexdigest()


def _validate_high_water(data, source):
    """Strict validation of a backup high-water record (F025-02).

    Shape: {"format": HIGH_WATER_FORMAT, "kind": ANCHOR_KIND,
    "registry_id": non-empty str, "generation_number": int >= 1,
    "journal_seq": int >= 0, "journal_tip": SHA-256 hex,
    "components_sha256": SHA-256 hex}. The record is the
    independent witness of what a backup root has published,
    kept OUTSIDE the root (a sibling file) so that rolling
    back the root's CURRENT pointer cannot roll the witness
    back with it. A malformed record proves nothing and is
    corruption, never silently ignored. Mirrors
    ulid_issuance.

    F032: the format is issuance-backup-high-water/2; the
    /2 record adds components_sha256 (see
    _components_digest), verified by _load_published_set
    on every load. A /1 record is refused by the format
    and key-set checks, not migrated implicitly.
    journal_tip is now checked as full lowercase hex, not
    length only (mirrors ulid_issuance).
    """
    if not isinstance(data, dict) or \
            set(data) != {"format", "kind", "registry_id",
                          "generation_number", "journal_seq",
                          "journal_tip", "components_sha256"}:
        raise StateCorruptedError(
            "%s: high-water record must be an object with "
            "exactly {format, kind, registry_id, "
            "generation_number, journal_seq, journal_tip, "
            "components_sha256}"
            % source)
    if data["format"] != HIGH_WATER_FORMAT or \
            data["kind"] != ANCHOR_KIND:
        raise StateCorruptedError(
            "%s: not a %s backup high-water record"
            % (source, ANCHOR_KIND))
    if not isinstance(data["registry_id"], str) or \
            not data["registry_id"]:
        raise StateCorruptedError(
            "%s: high-water registry_id must be a non-empty "
            "string" % source)
    number = data["generation_number"]
    if not isinstance(number, int) or isinstance(number, bool) \
            or number < 1:
        raise StateCorruptedError(
            "%s: high-water generation_number must be an "
            "integer >= 1" % source)
    seq = data["journal_seq"]
    if not isinstance(seq, int) or isinstance(seq, bool) or seq < 0:
        raise StateCorruptedError(
            "%s: high-water journal_seq must be an integer >= 0"
            % source)
    if not isinstance(data["journal_tip"], str) or \
            _HEX64_RE.fullmatch(data["journal_tip"]) is None:
        raise StateCorruptedError(
            "%s: high-water journal_tip must be a SHA-256 hex "
            "string" % source)
    if not isinstance(data["components_sha256"], str) or \
            _HEX64_RE.fullmatch(data["components_sha256"]) \
            is None:
        raise StateCorruptedError(
            "%s: high-water components_sha256 must be a "
            "SHA-256 hex string (F032)" % source)
    return data


_GENERATION_RE = re.compile(r"generation-(\d{6})\Z")
_HEX64_RE = re.compile(r"[0-9a-f]{64}\Z")


def _generation_name(number):
    return "%s%06d" % (GENERATION_PREFIX, number)


def _replay_journal(lines, source):
    """Verify the hash chain and replay all events.

    Returns (registry_id, last_seq, tip, records). Raises
    StateCorruptedError on any inconsistency -- including an issue
    event for a deleted record, which the API can never produce
    under the F020-04 terminal-deletion contract.
    """
    registry_id = None
    prev = None
    seq = -1
    records = {}
    for raw in lines:
        raw = raw.strip()
        if not raw:
            continue
        try:
            event = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise StateCorruptedError(
                "%s: journal line is not valid JSON (%s)"
                % (source, exc))
        if not isinstance(event, dict) or "hash" not in event:
            raise StateCorruptedError(
                "%s: journal event lacks its hash" % source)
        body = {k: v for k, v in event.items() if k != "hash"}
        if _event_hash(body) != event["hash"]:
            raise StateCorruptedError(
                "%s: journal hash chain is broken at seq %r"
                % (source, body.get("seq")))
        if body.get("prev") != prev:
            raise StateCorruptedError(
                "%s: journal prev-link mismatch at seq %r"
                % (source, body.get("seq")))
        if body.get("seq") != seq + 1:
            raise StateCorruptedError(
                "%s: journal seq is not contiguous at %r"
                % (source, body.get("seq")))
        seq = body["seq"]
        prev = event["hash"]
        etype = body.get("type")
        if seq == 0:
            if etype != "init" or \
                    not isinstance(body.get("registry_id"), str) or \
                    not body["registry_id"]:
                raise StateCorruptedError(
                    "%s: journal does not start with a valid init "
                    "event" % source)
            registry_id = body["registry_id"]
        elif etype == "issue":
            record_id = body.get("record_id")
            value = body.get("value")
            # F021-04: replay enforces the API's input contract --
            # a blank/non-string record_id is corruption, not a
            # value to silently accept.
            if not isinstance(record_id, str) or \
                    not record_id.strip() or \
                    not isinstance(value, int) or \
                    isinstance(value, bool):
                raise StateCorruptedError(
                    "%s: journal issue event at seq %d is "
                    "inconsistent" % (source, seq))
            entry = records.setdefault(
                record_id, {"last_issued": 0, "deleted": False})
            if entry["deleted"] or \
                    value != entry["last_issued"] + 1:
                raise StateCorruptedError(
                    "%s: journal issue event at seq %d is "
                    "inconsistent" % (source, seq))
            # F-RT-8: an issue event MAY carry body_sha256,
            # binding the number to the body it was issued
            # for. Absent = a legacy UNBOUND issuance (the
            # counter fact stands; body proof does not).
            # Present but malformed = corruption: the API
            # validates the shape before appending, so a
            # deviation means tampering or a defect.
            binding = body.get("body_sha256")
            if binding is not None and \
                    (not isinstance(binding, str) or
                     _HEX64_RE.fullmatch(binding) is None):
                raise StateCorruptedError(
                    "%s: journal issue event at seq %d has a "
                    "malformed body_sha256 binding (F-RT-8)"
                    % (source, seq))
            entry["last_issued"] = value
        elif etype == "delete":
            record_id = body.get("record_id")
            if not isinstance(record_id, str) or \
                    not record_id.strip():
                raise StateCorruptedError(
                    "%s: journal delete event at seq %d is "
                    "inconsistent" % (source, seq))
            entry = records.setdefault(
                record_id, {"last_issued": 0, "deleted": False})
            entry["deleted"] = True
        else:
            raise StateCorruptedError(
                "%s: unknown journal event type %r at seq %d"
                % (source, etype, seq))
    if registry_id is None:
        raise StateCorruptedError(
            "%s: journal is empty (no init event)" % source)
    return registry_id, seq, prev, records


def _tip_at_seq(lines, seq, source):
    """The journal's hash-chain tip at position `seq` (F021-01)."""
    _, _, tip, _ = _replay_journal(lines[:seq + 1], source)
    return tip


class StoredRevisionIssuer:
    """Per-record revision counters with journal + anchor (F020-01).

    anchor_path defaults to a sibling of the state directory so
    that deleting the whole directory cannot delete the anchor.
    """

    def __init__(self, directory, anchor_path=None):
        self.dir = Path(directory)
        _mkdir_persisted(self.dir)
        self.path = self.dir / STATE_NAME
        self.marker = self.dir / MARKER_NAME
        self.journal = self.dir / JOURNAL_NAME
        if anchor_path is None:
            name = self.dir.name or "registry"
            anchor_path = self.dir.parent / \
                (name + ".revision-anchor.json")
        self.anchor = Path(anchor_path)
        _check_anchor_location(self.dir, self.anchor)
        # Verified-state cache; see ulid_issuance for the shared
        # design. The key covers the anchor's FULL identity
        # (registry_id, seq, tip -- F022-01) and, since
        # F023-01/F023-02, the journal, snapshot and marker each
        # as a _file_identity (stat + content hash): size +
        # mtime_ns alone let a same-size journal edit with a
        # restored mtime pass as "unchanged". Construction always
        # verifies fully (cache starts empty).
        self._cache = None
        # F026-01 rule (iii): staging-named backup residue
        # reported by the most recent create_backup (empty
        # until one runs). Mirrors ulid_issuance.
        self.last_backup_residue = []
        self._initialize()

    def _cache_key(self):
        """Identity of everything the verified state depends on:
        (journal identity, snapshot identity, marker identity,
        anchor full identity), each file identity as produced by
        _file_identity. Returns None when the journal cannot be
        read at all, which disables the cache for this call: full
        verification then runs and raises the proper Fail Closed
        error for whatever is broken."""
        try:
            journal_id = _file_identity(self.journal)
            if journal_id is None:
                return None
            snapshot_id = _file_identity(self.path)
            marker_id = _file_identity(self.marker)
        except OSError:
            return None
        anchor = self._read_anchor()
        return (journal_id, snapshot_id, marker_id,
                None if anchor is None else (anchor["registry_id"],
                                              anchor["seq"],
                                              anchor["tip"]))

    @staticmethod
    def _copy_state(state):
        return {"registry_id": state["registry_id"],
                "seq": state["seq"], "tip": state["tip"],
                "records": {rid: dict(entry) for rid, entry
                            in state["records"].items()}}

    # ------------------------------------------------ persistence --

    def _write_state(self, state):
        _write_file_atomic(self.dir, STATE_NAME, json.dumps(
            {"format": STATE_FORMAT,
             "registry_id": state["registry_id"],
             "journal_seq": state["seq"],
             "journal_tip": state["tip"],
             "records": state["records"]},
            ensure_ascii=False, indent=1))

    def _write_marker(self, registry_id):
        _write_file_atomic(self.dir, MARKER_NAME, json.dumps(
            {"format": STATE_FORMAT, "state_file": STATE_NAME,
             "registry_id": registry_id}, ensure_ascii=False))

    def _write_anchor(self, state):
        _mkdir_persisted(self.anchor.parent)
        _write_file_atomic(self.anchor.parent, self.anchor.name,
                           json.dumps(
                               {"format": ANCHOR_FORMAT,
                                "kind": ANCHOR_KIND,
                                "registry_id": state["registry_id"],
                                "seq": state["seq"],
                                "tip": state["tip"]},
                               ensure_ascii=False))

    def _read_anchor(self):
        if not self.anchor.exists():
            return None
        try:
            with self.anchor.open(encoding="utf-8") as f:
                data = json.load(f)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise StateCorruptedError(
                "%s: anchor is not valid JSON (%s)"
                % (self.anchor, exc))
        return _validate_anchor(data, str(self.anchor))

    def _read_snapshot(self, path, source):
        try:
            with path.open(encoding="utf-8") as f:
                data = json.load(f)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise StateCorruptedError(
                "%s: state file is not valid JSON (%s)" % (source, exc))
        return _validate_state(data, source)

    def _append_journal(self, state, etype, **payload):
        event = {"seq": state["seq"] + 1, "type": etype,
                 "prev": state["tip"]}
        event.update(payload)
        event["hash"] = _event_hash(event)
        line = json.dumps(event, ensure_ascii=False, sort_keys=True)
        with self.journal.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
            f.flush()
            os.fsync(f.fileno())
        _fsync_dir(self.dir)
        state["seq"] = event["seq"]
        state["tip"] = event["hash"]
        return event

    def _load_locked(self):
        """Load and fully verify state (flock must be held).

        Returns the live state dict, or None if never initialized.
        Journal events past the snapshot are applied (idempotent
        crash recovery). See ulid_issuance for the shared design.
        """
        key = self._cache_key()
        if key is not None and self._cache is not None and \
                self._cache[0] == key:
            return self._copy_state(self._cache[1])
        anchor = self._read_anchor()
        if not self.path.exists():
            if self.marker.exists():
                raise StateLostError(
                    "revision issuer in %s was initialized before "
                    "but its state file is missing; Fail Closed "
                    "(F019-04)" % self.dir)
            if self.journal.exists():
                # F025-01: a journal without a snapshot is
                # partial state -- most plausibly a crash during
                # FIRST initialization (the journal is written
                # first). The F024 round licensed automatic
                # recovery of exactly this state through an
                # initialization-intent record, but her F025-01
                # repro forged that license (rollback to genesis
                # + deleted anchor + retro-fitted intent), so the
                # intent mechanism is REMOVED: no anchorless
                # partial state is auto-recovered, a crashed first
                # initialization included. With no anchor, the
                # missing snapshot is state LOSS (the journal is
                # evidence of an initialization whose completion
                # nothing external witnessed); under a live
                # anchor, the same partiality contradicts a
                # witness and is corruption. Either way, recovery
                # is the documented human-confirmation procedure,
                # never an automatic adoption. Mirrors
                # ulid_issuance.
                if anchor is None:
                    raise StateLostError(
                        "revision issuer in %s has a journal but "
                        "no state file and no recovery anchor; a "
                        "partial initialization (possibly a "
                        "crashed first init) cannot prove itself "
                        "complete or latest, and is NOT "
                        "auto-recovered -- human confirmation is "
                        "required (F025-01)" % self.dir)
                raise StateCorruptedError(
                    "%s: a journal exists without a state file; "
                    "partial state, refusing to guess" % self.dir)
            if anchor is not None:
                raise StateLostError(
                    "revision issuer state directory %s is gone but "
                    "its recovery anchor survives (registry %s, "
                    "high-water seq %d); refusing to restart "
                    "counters at 1 (F020-01)"
                    % (self.dir, anchor["registry_id"], anchor["seq"]))
            return None
        snapshot = self._read_snapshot(self.path, str(self.path))
        if not self.journal.exists():
            raise StateCorruptedError(
                "%s: state file exists but its issuance journal is "
                "missing; history cannot be reconstructed (F020-01)"
                % self.dir)
        with self.journal.open(encoding="utf-8") as f:
            lines = f.readlines()
        registry_id, jseq, tip, records = \
            _replay_journal(lines, str(self.journal))
        if registry_id != snapshot["registry_id"]:
            raise StateCorruptedError(
                "%s: journal and snapshot name different registries"
                % self.dir)
        # F023-01: the initialized marker is part of the verified
        # state set, not a presence flag. If it EXISTS, its
        # content is strictly validated on this normal load path
        # (previously only backup and restore markers were) and
        # must name THIS registry; a marker naming another
        # registry, or malformed marker content, is corruption
        # and is never repaired. If it is ABSENT next to a live
        # state file, that alone is not fatal -- see the adoption
        # block below for the specified handling.
        marker_missing = not self.marker.exists()
        if not marker_missing:
            marker = _read_marker_file(self.marker,
                                       str(self.marker))
            if marker["registry_id"] != registry_id:
                raise StateCorruptedError(
                    "%s: initialized marker names registry %s "
                    "but the journal proves registry %s; the "
                    "marker is not a witness for this registry "
                    "(F023-01)"
                    % (self.dir, marker["registry_id"],
                       registry_id))
        if jseq < snapshot["journal_seq"]:
            raise StateCorruptedError(
                "%s: journal ends at seq %d but the snapshot "
                "reflects seq %d; history was truncated"
                % (self.dir, jseq, snapshot["journal_seq"]))
        _, _, _, prefix_records = _replay_journal(
            lines[:snapshot["journal_seq"] + 1], str(self.journal))
        if prefix_records != snapshot["records"]:
            raise StateCorruptedError(
                "%s: snapshot does not match its journal prefix"
                % self.dir)
        state = {"registry_id": registry_id, "seq": jseq, "tip": tip,
                 "records": records}
        if anchor is not None:
            if anchor["registry_id"] != registry_id:
                raise StateCorruptedError(
                    "%s: recovery anchor names a different registry "
                    "(%s)" % (self.dir, anchor["registry_id"]))
            if anchor["seq"] > jseq:
                raise StateLostError(
                    "revision issuer in %s reaches only journal seq "
                    "%d, but its recovery anchor proves issuance up "
                    "to seq %d; the state was rolled back and the "
                    "missing history cannot be reconstructed -- "
                    "UNAVAILABLE (F020-01)"
                    % (self.dir, jseq, anchor["seq"]))
            # F021-01: the journal's history must pass through the
            # anchor's exact (seq, tip) point; a same-seq alternate
            # history is corruption. Checked BEFORE any adoption
            # write, so the anchor never advances from a failing
            # journal.
            if _tip_at_seq(lines, anchor["seq"],
                           str(self.journal)) != anchor["tip"]:
                raise StateCorruptedError(
                    "%s: journal tip at the anchor's seq %d does "
                    "not match the recovery anchor; the live "
                    "history is not the witnessed history -- "
                    "refusing to adopt it or to move the anchor "
                    "(F021-01)"
                    % (self.dir, anchor["seq"]))
        if anchor is None:
            # F024-01, hardened by F025-01: an initialized state
            # whose recovery anchor is GONE. The journal proves
            # internal consistency, never that it is the LATEST
            # history, so the anchor is never rebuilt from it and
            # nothing is written (no marker recreation either:
            # marker repair is permitted only with a matching
            # anchor in place). F024-01's single exception -- a
            # crashed FIRST initialization proven by an intent
            # record -- is REMOVED (F025-01): her repro
            # retro-fitted a formally valid intent onto a
            # rolled-back genesis state and had the old history
            # adopted as a fresh initialization, and an intent's
            # authenticity cannot be proven inside this threat
            # model. A crashed first initialization now lands
            # here too, indistinguishably from a later anchor
            # loss, and both require human confirmation.
            raise StateLostError(
                "revision issuer in %s is initialized "
                "(journal seq %d) but its recovery anchor is "
                "missing; the local journal cannot prove it "
                "is the latest history, so the anchor is NOT "
                "rebuilt from it -- UNAVAILABLE. Recovery "
                "requires human confirmation (restore a "
                "verified backup into a NEW directory; see "
                "ulid_issuance's module docstring) "
                "(F024-01/F025-01)"
                % (self.dir, jseq))
        if jseq != snapshot["journal_seq"]:
            self._write_state(state)
        if marker_missing:
            # F023-01, the specified absence handling: the marker
            # is recreated ONLY here, after every verification
            # above has passed (journal chain, snapshot prefix
            # match, anchor (seq, tip) point check), naming
            # exactly the journal-proven registry_id. The journal
            # is the primary witness -- its init event carries the
            # registry_id -- and the marker's unique role is the
            # state-file-missing case (handled in the branch at
            # the top of this method), so recreating it from a
            # fully verified journal destroys no evidence and
            # cannot launder a rollback: a rolled-back journal
            # fails the anchor check above before this point is
            # reached. The legitimate producer of this state is a
            # crash during first initialization, which writes the
            # journal and snapshot before the marker.
            # F024-01 gate: this point is reached ONLY with a
            # matching anchor in place -- never for an
            # anchorless initialized state, which raised
            # StateLostError before any write.
            self._write_marker(registry_id)
        if anchor is None or anchor["seq"] != jseq or \
                anchor["tip"] != tip:
            self._write_anchor(state)
        self._cache = (self._cache_key(), self._copy_state(state))
        return state

    def _initialize(self):
        """Locked first-init / adoption / loss detection (F019-04B)."""
        lock_path = self.dir / LOCK_NAME
        with open(lock_path, "a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                state = self._load_locked()
                if state is None:
                    registry_id = secrets.token_hex(16)
                    # F025-01: no initialization-intent record
                    # is written (the F024 mechanism was removed
                    # -- its authenticity was forgeable). A crash
                    # in the sequence below leaves an anchorless
                    # partial state that the next load refuses
                    # with StateLostError; completing or retiring
                    # it is a human decision, not an automatic
                    # recovery.
                    state = {"registry_id": registry_id, "seq": -1,
                             "tip": None, "records": {}}
                    genesis = {"seq": 0, "type": "init",
                               "registry_id": registry_id,
                               "prev": None}
                    genesis["hash"] = _event_hash(genesis)
                    _write_file_atomic(
                        self.dir, JOURNAL_NAME,
                        json.dumps(genesis, ensure_ascii=False,
                                   sort_keys=True) + "\n")
                    state["seq"] = 0
                    state["tip"] = genesis["hash"]
                    self._write_state(state)
                    self._write_marker(registry_id)
                    self._write_anchor(state)
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def _locked(self, fn):
        lock_path = self.dir / LOCK_NAME
        with open(lock_path, "a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                state = self._load_locked()
                if state is None:
                    raise StateLostError(
                        "revision issuer in %s is not initialized"
                        % self.dir)
                emitted = []

                def emit(etype, **payload):
                    emitted.append(
                        self._append_journal(state, etype, **payload))

                result = fn(state, emit)
                if emitted:
                    self._write_state(state)
                    self._write_anchor(state)
                    self._cache = (self._cache_key(),
                                   self._copy_state(state))
                return result
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def _verified_records(self):
        """Journal-verified records for the READ APIs (F022-02).

        Replaces the pre-F022 _read(), which served the snapshot
        directly: a snapshot last_issued rewritten to 42 -- journal
        untouched, still proving 1 -- was returned as the record's
        counter. Now the flock is taken and the full _load_locked()
        verification runs (journal hash chain, snapshot<->journal
        prefix comparison, anchor identity + (seq, tip) point
        check); any inconsistency raises StateCorruptedError /
        StateLostError and NO value is served. Fail Closed.
        """
        lock_path = self.dir / LOCK_NAME
        with open(lock_path, "a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                state = self._load_locked()
                if state is None:
                    raise StateLostError(
                        "revision issuer in %s is not initialized"
                        % self.dir)
                return state["records"]
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    # ------------------------------------------------------ backup --

    # Component names a backup is made of, in commit order.
    _BACKUP_COMPONENTS = (JOURNAL_NAME, STATE_NAME, MARKER_NAME,
                          BACKUP_META_NAME)

    def _read_backup_components(self, gen_fd, gen_label):
        """Read each component of one generation EXACTLY ONCE
        through the safe-read path (F030-01/F030-02).

        Returns {name: bytes}. A genuinely missing component
        is StateCorruptedError (a published generation is
        complete by contract); symlinks, FIFOs, directories
        in a component's place, oversize files and mid-read
        changes are StateCorruptedError from the safe-read
        path itself. Callers validate and use THESE bytes
        only -- the generation's files are never re-read, so
        what is verified against the witness is byte-for-byte
        what restore() writes (the F022-03 contract, restored
        as a structural property by F030-01: there is no
        second read left in the code to diverge).
        """
        components = {}
        for name in self._BACKUP_COMPONENTS:
            data = _safe_read_bytes_at(
                gen_fd, name, "%s/%s" % (gen_label, name))
            if data is None:
                raise StateCorruptedError(
                    "backup %s has no %s" % (gen_label, name))
            components[name] = data
        return components

    @staticmethod
    def _validate_backup_meta(meta, source):
        """Strict TYPED validation of backup meta (F030-04).

        Every field is checked for its exact type, not just
        its value: in Python True == 1 and 1.0 == 1, so an
        isinstance(int) check alone lets a bool or float
        generation through (her repro set generation=True
        and created_at to a dict, and both issuers restored
        the set). generation must be exactly int (bool is
        rejected by the exact-type check, float likewise);
        created_at must be a string that parses as a
        timezone-aware ISO 8601 timestamp; journal_tip must
        be exactly 64 lowercase hex characters; format and
        kind must be the exact strings; registry_id a
        non-empty string (the registry_id form used by every
        other validator in this module).
        """
        if not isinstance(meta, dict) or \
                set(meta) != {"format", "kind", "registry_id",
                              "generation", "journal_tip",
                              "created_at"}:
            raise StateCorruptedError(
                "%s: backup meta must be an object with "
                "exactly {format, kind, registry_id, "
                "generation, journal_tip, created_at}" % source)
        if meta["format"] != BACKUP_FORMAT or \
                meta["kind"] != ANCHOR_KIND:
            raise StateCorruptedError(
                "%s: backup meta format/kind mismatch" % source)
        if not isinstance(meta["registry_id"], str) or \
                not meta["registry_id"]:
            raise StateCorruptedError(
                "%s: backup meta registry_id must be a "
                "non-empty string" % source)
        generation = meta["generation"]
        if type(generation) is not int or generation < 0:
            raise StateCorruptedError(
                "%s: backup meta generation must be an "
                "integer >= 0 given as a JSON integer (bool "
                "and float are not integers here) (F030-04)"
                % source)
        tip = meta["journal_tip"]
        if not isinstance(tip, str) or \
                _HEX64_RE.fullmatch(tip) is None:
            raise StateCorruptedError(
                "%s: backup meta journal_tip must be a "
                "64-character hex SHA-256 (F030-04)" % source)
        created = meta["created_at"]
        if not isinstance(created, str):
            raise StateCorruptedError(
                "%s: backup meta created_at must be an "
                "ISO 8601 timestamp string (F030-04)" % source)
        try:
            parsed = datetime.fromisoformat(created)
        except ValueError:
            raise StateCorruptedError(
                "%s: backup meta created_at is not a valid "
                "ISO 8601 timestamp (F030-04)" % source)
        if parsed.tzinfo is None or \
                parsed.tzinfo.utcoffset(parsed) is None:
            raise StateCorruptedError(
                "%s: backup meta created_at must carry a "
                "timezone (F030-04)" % source)
        return meta

    def _validate_backup_components(self, components, backup_dir):
        """Fully validate backup BYTES read ONCE by
        _read_backup_components (F022-03/F030-01).

        Returns (meta, snapshot). Raises StateCorruptedError
        on any deviation -- including a missing or malformed
        initialized marker, which the pre-F020 restore
        accepted silently. All parsing and cross-checks run
        on the in-memory bytes, so the values validated here
        are exactly the values restore() writes, and exactly
        the values _load_published_set checks against the
        high-water witness.
        """
        backup_dir = Path(backup_dir)
        try:
            meta = json.loads(
                components[BACKUP_META_NAME].decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise StateCorruptedError(
                "backup meta is not valid JSON (%s)" % exc)
        self._validate_backup_meta(meta, "%s (backup)"
                                   % backup_dir)
        # F021-03: presence alone proves nothing -- the marker's
        # CONTENT is strictly validated and must name this backup's
        # registry. A corrupt marker fails the backup here, before
        # restore writes anything.
        try:
            marker_data = json.loads(
                components[MARKER_NAME].decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise StateCorruptedError(
                "backup %s: marker is not valid JSON (%s)"
                % (backup_dir, exc))
        marker = _validate_marker(marker_data,
                                  "%s (backup)" % backup_dir)
        if marker["registry_id"] != meta["registry_id"]:
            raise StateCorruptedError(
                "backup %s: marker names registry %s but the "
                "backup meta names %s"
                % (backup_dir, marker["registry_id"],
                   meta["registry_id"]))
        try:
            snapshot_data = json.loads(
                components[STATE_NAME].decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise StateCorruptedError(
                "backup %s: state file is not valid JSON (%s)"
                % (backup_dir, exc))
        snapshot = _validate_state(snapshot_data,
                                   "%s (backup)" % backup_dir)
        journal_path = backup_dir / JOURNAL_NAME
        try:
            journal_text = components[JOURNAL_NAME].decode("utf-8")
        except UnicodeDecodeError as exc:
            raise StateCorruptedError(
                "backup %s: journal is not valid UTF-8 (%s)"
                % (backup_dir, exc))
        lines = journal_text.splitlines()
        registry_id, jseq, tip, records = \
            _replay_journal(lines, str(journal_path))
        if registry_id != snapshot["registry_id"] or \
                registry_id != meta["registry_id"] or \
                jseq != snapshot["journal_seq"] or \
                jseq != meta["generation"] or \
                tip != snapshot["journal_tip"] or \
                tip != meta["journal_tip"] or \
                records != snapshot["records"]:
            raise StateCorruptedError(
                "backup %s: meta, snapshot and journal disagree"
                % backup_dir)
        return meta, snapshot

    # --------------------------------------- high-water record --

    @staticmethod
    def _high_water_file(backup_dir):
        """The published-generation high-water record (F025-02).

        A SIBLING of the backup root ("<root-name>.published-
        high-water.json"), beside the destination lock file:
        rolling back everything INSIDE the root (CURRENT
        included) cannot roll this witness back with it.
        """
        backup_dir = Path(backup_dir)
        return backup_dir.parent / (backup_dir.name +
                                    HIGH_WATER_SUFFIX)

    def _read_high_water(self, backup_dir):
        """The high-water record, or None if genuinely absent.

        F030-02: the record is read through the safe-read
        path, once: a symlink in its place (broken included)
        is an anomaly, not an absence; a FIFO or directory
        is refused before it can block. Malformed content is
        StateCorruptedError (a witness that cannot be read
        proves nothing and is never ignored)."""
        path = self._high_water_file(backup_dir)
        raw = _safe_read_bytes(path, str(path))
        if raw is None:
            return None
        try:
            data = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise StateCorruptedError(
                "%s: high-water record is not valid JSON (%s)"
                % (path, exc))
        return _validate_high_water(data, str(path))

    def _write_high_water(self, backup_dir, number, meta,
                          components):
        """Atomically record a publication in the high-water
        witness (F025-02): the generation number just published
        and its journal position (seq + tip) at backup time. The
        atomic write fsyncs the containing directory, so the
        record's own entry is durable too.

        F032: the record also carries components_sha256, the
        digest of the generation's four component byte
        strings (_components_digest), computed by the caller
        over the VALIDATED staged bytes -- so the witness
        binds every byte it claims, the meta's created_at
        included (gate finding F-RT2-01, stronger form).
        Mirrors ulid_issuance."""
        path = self._high_water_file(backup_dir)
        _write_file_atomic(
            path.parent, path.name,
            json.dumps(
                {"format": HIGH_WATER_FORMAT, "kind": ANCHOR_KIND,
                 "registry_id": meta["registry_id"],
                 "generation_number": number,
                 "journal_seq": meta["generation"],
                 "journal_tip": meta["journal_tip"],
                 "components_sha256":
                     _components_digest(components)},
                ensure_ascii=False))

    def _load_published_set(self, backup_dir, root_fd):
        """Load and FULLY verify the published set in ONE read
        pass (F030-01; replaces _verify_current_witness,
        _read_current and _resolve_backup_set).

        Reads, each exactly once and through the safe-read
        path (F030-02): the high-water witness, CURRENT, and
        the four components of the generation CURRENT names.
        The SAME bytes are then checked for internal
        consistency (journal chain, snapshot, marker, meta)
        AND against the witness (registry_id, journal seq,
        journal tip, and -- F032 -- the components digest
        the witness bound at publication time, which covers
        every byte of the four components, the meta's
        created_at included). Returns None ONLY for a virgin root
        (no CURRENT, no generation directories, no witness).
        On success returns a dict with the verified bytes and
        their parsed forms:

            {"gen_name", "gen_number", "components", "meta",
             "snapshot", "hw"}

        restore() restores from "components" and nothing
        else; create_backup() decides from "meta"/"hw" and
        nothing else. There is no second read anywhere in
        either path, so the F030-01 substitution (same
        registry_id, same seq, different tip, swapped in
        between a verification read and a restore read) has
        no window left: a set whose tip differs from the
        witness is refused by THIS load, before the
        destination is touched.

        Fail Closed cases, as before (F025-02/F026-01):
          * CURRENT missing while generation directories or
            a witness remain -> StateLostError.
          * Witness missing while a published generation
            exists -> StateLostError.
          * A final-named generation numbered ABOVE the
            witness -> StateCorruptedError (rule (i): a
            final-named directory is evidence a publication
            happened; one the witness does not claim means
            the pointer/witness pair was rewound together,
            or the directory was planted; it is never
            adopted by inference and never treated as
            residue).
          * CURRENT naming a generation other than the
            witness's, or a generation whose meta disagrees
            with the witness -> StateCorruptedError. No
            auto-repair.
          * A generation-named entry that is a symlink or
            not a directory -> StateCorruptedError (F030-02).
          * A failure of the scan itself -- the root
            listing, a generation entry's stat, or the
            generation directory's open -- is
            StateCorruptedError, never a raw OSError
            (F031): an entry that vanishes or is replaced
            between the listing, the stat and the open
            means the root's contents cannot be proven,
            which is the same verdict every other read on
            this path reaches through the safe-read
            wrappers. No raw OSError escapes the backup
            load path.
        """
        backup_dir = Path(backup_dir)
        hw = self._read_high_water(backup_dir)
        generations = []
        try:
            root_names = os.listdir(root_fd)
        except OSError as exc:
            raise StateCorruptedError(
                "backup root %s: the generation scan could "
                "not list the root directory (%s); the "
                "published set cannot be proven -- Fail "
                "Closed (F031)" % (backup_dir, exc))
        for name in root_names:
            match = _GENERATION_RE.fullmatch(name)
            if match is None:
                continue
            try:
                st = os.stat(name, dir_fd=root_fd,
                             follow_symlinks=False)
            except OSError as exc:
                raise StateCorruptedError(
                    "backup root %s: generation entry %s "
                    "vanished or became unreadable between "
                    "the directory listing and its stat "
                    "(%s); the scan cannot prove the root's "
                    "contents -- Fail Closed (F031)"
                    % (backup_dir, name, exc))
            if stat.S_ISLNK(st.st_mode) or \
                    not stat.S_ISDIR(st.st_mode):
                raise StateCorruptedError(
                    "backup root %s: generation entry %s is "
                    "not a real directory (symlink or other "
                    "file type); a generation directory is "
                    "never a link (F030-02)"
                    % (backup_dir, name))
            generations.append((name, int(match.group(1))))
        gen_numbers = [number for _, number in generations]
        current_raw = _safe_read_bytes_at(
            root_fd, CURRENT_NAME,
            "%s/%s" % (backup_dir, CURRENT_NAME))
        if current_raw is None:
            if generations or hw is not None:
                raise StateLostError(
                    "backup root %s has publication evidence "
                    "(%d generation directories, high-water "
                    "record %s) but no CURRENT pointer; the "
                    "published state cannot be proven -- Fail "
                    "Closed, human confirmation required "
                    "(F025-02)"
                    % (backup_dir, len(generations),
                       "present" if hw is not None else "absent"))
            return None
        try:
            current_name = current_raw.decode("utf-8").strip()
        except UnicodeDecodeError as exc:
            raise StateCorruptedError(
                "backup root %s: CURRENT is not valid UTF-8 "
                "(%s)" % (backup_dir, exc))
        if not _GENERATION_RE.fullmatch(current_name):
            raise StateCorruptedError(
                "backup root %s: CURRENT does not name a "
                "generation directory: %r"
                % (backup_dir, current_name))
        number = int(_GENERATION_RE.fullmatch(
            current_name).group(1))
        if number not in gen_numbers:
            raise StateCorruptedError(
                "backup root %s: CURRENT names %s but that "
                "generation directory is missing"
                % (backup_dir, current_name))
        if hw is None:
            raise StateLostError(
                "backup root %s publishes %s but its "
                "independent high-water record (%s) is missing; "
                "freshness cannot be proven -- Fail Closed, "
                "human confirmation required (F025-02)"
                % (backup_dir, current_name,
                   self._high_water_file(backup_dir)))
        if gen_numbers and \
                max(gen_numbers) > hw["generation_number"]:
            raise StateCorruptedError(
                "backup root %s: generation %s exists under "
                "its final name but the high-water record "
                "claims publication only up to generation %d; "
                "a final-named generation the witness does not "
                "claim is a contradiction (the known cause is "
                "CURRENT and the witness rolled back together) "
                "-- Fail Closed, never adopted, never treated "
                "as residue; human recovery per the module "
                "docstring (F026-01)"
                % (backup_dir,
                   _generation_name(max(gen_numbers)),
                   hw["generation_number"]))
        if hw["generation_number"] != number:
            raise StateCorruptedError(
                "backup root %s: CURRENT names generation %d "
                "but the high-water record proves publication "
                "up to generation %d; the pointer and the "
                "witness disagree (a rolled-back CURRENT is the "
                "known cause) -- Fail Closed, no auto-repair "
                "(F025-02)"
                % (backup_dir, number, hw["generation_number"]))
        try:
            gen_fd = os.open(current_name,
                             os.O_RDONLY | os.O_DIRECTORY
                             | os.O_NOFOLLOW,
                             dir_fd=root_fd)
        except OSError as exc:
            raise StateCorruptedError(
                "backup root %s: generation directory %s "
                "could not be opened after the scan (%s); "
                "the entry may have been replaced between "
                "the scan and the open -- Fail Closed "
                "(F031)" % (backup_dir, current_name, exc))
        try:
            gen_label = "%s/%s" % (backup_dir, current_name)
            components = self._read_backup_components(
                gen_fd, gen_label)
        finally:
            os.close(gen_fd)
        meta, snapshot = self._validate_backup_components(
            components, backup_dir / current_name)
        if meta["registry_id"] != hw["registry_id"] or \
                meta["generation"] != hw["journal_seq"] or \
                meta["journal_tip"] != hw["journal_tip"]:
            raise StateCorruptedError(
                "backup root %s: generation %s's meta "
                "(registry %s, journal seq %d) does not match "
                "the high-water record (registry %s, journal "
                "seq %d); the witnessed publication is not what "
                "CURRENT points at -- Fail Closed (F025-02)"
                % (backup_dir, current_name,
                   meta["registry_id"], meta["generation"],
                   hw["registry_id"], hw["journal_seq"]))
        # F032: the witness binds the generation's BYTES:
        # the digest of the four components as read here
        # must equal the digest recorded at publication
        # time, so ANY at-rest divergence of the published
        # generation -- a created_at-only meta edit
        # included, undetectable by every pre-F032 load
        # path -- fails closed on every load. Mirrors
        # ulid_issuance (whose _load_published_set carries
        # the full text).
        if _components_digest(components) != \
                hw["components_sha256"]:
            raise StateCorruptedError(
                "backup root %s: generation %s's component "
                "bytes do not match the digest the high-water "
                "record bound at publication time "
                "(components_sha256); the published bytes "
                "diverge from the witnessed set -- Fail "
                "Closed, no auto-repair (F032)"
                % (backup_dir, current_name))
        return {"gen_name": current_name, "gen_number": number,
                "components": components, "meta": meta,
                "snapshot": snapshot, "hw": hw}

    @staticmethod
    def _check_root_binding(published, hw, registry_id):
        """Refuse to publish into a root bound to another
        registry (F029; enforced on the F030-03 early load).

        _load_published_set proves that CURRENT, the
        high-water witness and the published generation's
        meta agree WITH EACH OTHER; this check compares them
        against the registry doing the publishing. Until
        F029 nothing did: a second registry pointed at the
        same root published silently -- the witness was
        overwritten to name the second registry at the next
        generation number, the first registry's generations
        were orphaned, and a later restore of the root
        yielded the second registry's state with no error
        anywhere (pre-submission red-team finding, both
        issuers).

        A backup root is bound to exactly one registry --
        the one its witness / CURRENT name. If either names
        a registry_id different from the publisher's, the
        publish is refused (StateRestoreError) BEFORE the
        probe, before staging is created, and before any
        witness or CURRENT write, with the destination
        untouched: the publisher can be pointed at its own
        root and the call retried. A virgin root (no
        witness, no published set) binds to its first
        publisher; a root naming the publisher proceeds
        normally. The check runs on the bytes the single
        load already verified -- it performs no reads of
        its own (F030-01/F030-03).
        """
        if hw is not None and hw["registry_id"] != registry_id:
            raise StateRestoreError(
                "backup root is bound to registry %s "
                "(its high-water record names that registry) "
                "but the publishing registry is %s; refusing "
                "to publish into another registry's root -- "
                "Fail Closed, destination untouched "
                "(F029/F030-03)"
                % (hw["registry_id"], registry_id))
        if published is not None and \
                published["meta"]["registry_id"] != registry_id:
            raise StateRestoreError(
                "backup root is bound to registry %s "
                "(its CURRENT generation %s names that "
                "registry) but the publishing registry is "
                "%s; refusing to publish into another "
                "registry's root -- Fail Closed, destination "
                "untouched (F029/F030-03)"
                % (published["meta"]["registry_id"],
                   published["gen_name"], registry_id))

    @staticmethod
    def _backup_lock_file(backup_dir):
        """Per-destination lock file for backups (F023-03).

        A SIBLING of the backup directory ("<name>.backup.lock"):
        publishing renames the backup directory itself, so the
        lock must not live inside it. create_backup() publishes
        under this lock and restore() reads the published set
        under it, so the two can never interleave.
        """
        backup_dir = Path(backup_dir)
        return backup_dir.parent / (backup_dir.name + ".backup.lock")

    @staticmethod
    def _backup_residue_names(backup_dir, root_fd=None,
                              exclude=None):
        """Staging-named residue of the backup root
        (F026-01 rule (iii), scope updated by F028-01).

        Returns the sorted names of residue entries in BOTH
        layouts:
          * current (F028-01): ".backup-stage-*" and
            ".backup-probe-*" entries INSIDE the root --
            staging a create_backup built but never
            published, and probes a publish never removed,
            left behind when the process died before its
            in-process cleanup could run;
          * legacy (pre-F028): ".<root>.backup-stage-*"
            siblings BESIDE the root, the only form
            F027-or-earlier code can have left.
        Residue is ignorable for correctness (nothing reads
        it as a backup; the generation scan fullmatches
        generation-NNNNNN names only) but REPORTABLE:
        callers surface it (create_backup on
        last_backup_residue, restore on the returned
        instance's backup_residue) and it is never deleted
        automatically. `exclude` is the caller's own
        in-flight staging NAME, which is not residue.

        Liveness (F030-03): residue is only ever SCANNED
        while the caller holds the destination lock, and
        since F030-03 a staging directory is only ever
        CREATED while its creator holds that same lock --
        so a staging entry visible to a scanner holding the
        lock cannot belong to a live publisher: any live
        publisher's stage is created and published (or
        cleaned up) entirely inside its own lock tenure,
        invisible to the scan at every instant the scanner
        can run. The mechanism is the lock discipline
        itself, not a pid/liveness probe; its limit is that
        it covers only writers that follow this module's
        protocol (a stage planted by foreign or pre-F030
        code is reported as residue, which is the safe
        direction: reported, never deleted, never read as
        a backup).
        """
        backup_dir = Path(backup_dir)
        exclude_name = Path(exclude).name if exclude else None
        found = []
        if root_fd is not None:
            root_names = os.listdir(root_fd)
        elif backup_dir.is_dir():
            root_names = [entry.name
                          for entry in backup_dir.iterdir()]
        else:
            root_names = []
        for name in root_names:
            if (name.startswith(".backup-stage-")
                    or name.startswith(".backup-probe-")) and \
                    name != exclude_name:
                found.append(name)
        prefix = ".%s.backup-stage-" % backup_dir.name
        parent = backup_dir.parent
        if parent.is_dir():
            for entry in parent.iterdir():
                if entry.name.startswith(prefix) and \
                        entry.name != exclude_name:
                    found.append(entry.name)
        return sorted(found)

    def create_backup(self, backup_dir, _snapshot_hook=None,
                      _publish_hook=None, _witness_hook=None):
        """Back up one consistent generation into the backup root.

        The state snapshot is taken under the registry lock, so
        the backup is one consistent generation, identified by
        (registry_id, generation = journal seq, journal tip).

        F023-03: creation is exclusive and atomic per destination.
        The pre-F023 code wrote the four component files straight
        into backup_dir AFTER releasing the registry lock, so two
        concurrent create_backup() calls to the same destination
        interleaved their writes and BOTH reported success over a
        mixed, unrestorable set. Now the set is built in a
        dedicated staging directory, fsynced, and verified AS
        WRITTEN (the staged bytes are re-read and fully
        validated); only a verified set is published, under the
        per-destination lock. Success is reported only after
        that verified publish. _snapshot_hook is a test-only seam
        invoked after the snapshot is taken and before the
        destination lock is acquired -- the window in which her
        concurrent-backup race lived (its position is unchanged
        by F030-03: the seam has always marked "snapshot taken,
        publish not yet begun").

        F024-02: publishing is a GENERATION scheme, replacing the
        F023-03 rename-onto-destination publish (which first
        moved the previous set aside: two renames, and a failure
        between them left no backup at the destination at all).
        The verified staged set is renamed to the next immutable
        generation directory (generation-000001, ...) under the
        backup root, and the CURRENT pointer is then updated
        atomically (temp file + rename) as the FINAL step.
        Publishing never deletes or moves old generations, so a
        crash at any step leaves the previous generation
        reachable through CURRENT and restorable; a generation
        directory placed but not yet pointed at is unpublished
        residue, never read as a backup. Retention/pruning of old
        generations is a separate explicit operation and is NOT
        part of create_backup. _publish_hook is a test-only seam
        invoked under the destination lock after the generation
        directory is placed and before CURRENT is updated -- the
        exact window in which her F024-02 failure injection
        lived. Returns the published generation's state-file
        path.

        F026-01: the publication ORDER inside the destination
        lock changed (see _publish_generation_locked): the
        high-water witness is updated FIRST, claiming the new
        generation number with the staged set's journal
        (seq, tip); the staging directory is then renamed to
        its final generation name; CURRENT is updated LAST.
        _witness_hook is a test-only seam invoked under the
        lock after the witness update and before the rename --
        the crash boundary her F026-02 boundary (2) names.
        Pre-existing staging-named residue in or next to the
        root is recorded on this instance as last_backup_residue
        (rule (iii)): reported, never deleted automatically.

        [SUPERSEDED -- history only (F030-06)] F027-01: the
        destination configuration was validated before any of
        that (her option A): the root was created via
        _mkdir_persisted() and _check_backup_filesystem()
        compared the st_dev of the root against the st_dev of
        its parent. That guard and both of its call sites were
        REMOVED by F028-01; nothing in the current code compares
        st_dev. This paragraph is retained as the record of the
        F027 round, not as a description of current behavior.

        F028-01: option A is REPLACED by her option B (see
        the module docstring). The staging directory is
        built INSIDE the root, the st_dev check is gone,
        and _publish_generation_locked() proves the rename
        path with a probe before the witness update. A root
        on any mount topology -- its own mount point
        included -- now publishes normally.

        F029: the root must also belong to THIS registry
        (see the module docstring): publication refuses a
        root whose witness or CURRENT names a different
        registry, before anything is written.

        F030-03: the ORDER is now her recommended one, end to
        end: (1) the snapshot is taken under the source lock,
        which is then released; (2) the destination lock is
        acquired; (3) the root binding is checked; (4) the
        CURRENT/witness consistency is verified (steps (3)
        and (4) both run on the single load of
        _load_published_set, F030-01); (5) staging is created
        INSIDE the root and the set is built and verified
        there; then the F026-01 publication order (witness,
        rename, CURRENT) completes -- all under the SAME
        destination lock, held from staging creation through
        publication completion. The pre-F030 order created
        staging and wrote the four component bodies BEFORE
        the destination lock and the binding check: a foreign
        registry's journal/snapshot/marker/meta therefore
        landed inside the owner's root before the refusal,
        and a crash in that window left them there as
        residue (her F030-03 repro). Now a foreign registry
        is refused before any of its bytes enter the root,
        in the crash case as in the clean case.

        F032 (pre-submission red-team gate on the F031
        bundle, findings F-RT2-01/F-RT2-02; mirrors
        ulid_issuance): the entry directory creation and
        the destination lock acquisition are inside the
        documented taxonomy (StateRestoreError on OS
        failure -- F-RT2-02), and the publication this
        call drives settles its claims only over bytes
        verified at the point of settling (see
        _publish_generation_locked, F032 paragraph).
        """
        backup_dir = Path(backup_dir)
        # F032 (gate finding F-RT2-02): the entry directory
        # creation is inside the backup path's taxonomy --
        # an OS failure here (a parent component of the
        # root is a regular file was the gate's measured
        # shape: raw FileExistsError) is an environment
        # refusal of the destination, StateRestoreError,
        # nothing written. _mkdir_persisted itself stays
        # unwrapped for the registry's own state paths.
        # Mirrors ulid_issuance.
        try:
            _mkdir_persisted(backup_dir.parent)
            _mkdir_persisted(backup_dir)
        except OSError as exc:
            raise StateRestoreError(
                "backup root %s could not be created (%s); "
                "the destination environment refuses the "
                "backup before anything is written -- fix "
                "the destination and retry (F032)"
                % (backup_dir, exc))
        # (1) Snapshot under the source lock; the source lock
        # is released before the destination lock is taken
        # (F030-03 recommended order, step 1).
        lock_path = self.dir / LOCK_NAME
        with open(lock_path, "a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                state = self._load_locked()
                if state is None:
                    raise StateLostError("revision issuer in %s is not initialized" % self.dir)
                with self.journal.open("rb") as f:
                    journal_raw = f.read()
                meta = {"format": BACKUP_FORMAT, "kind": ANCHOR_KIND,
                        "registry_id": state["registry_id"],
                        "generation": state["seq"],
                        "journal_tip": state["tip"],
                        "created_at": datetime.now().astimezone()
                        .isoformat()}
                components = {
                    JOURNAL_NAME: journal_raw,
                    STATE_NAME: json.dumps(
                        {"format": STATE_FORMAT,
                         "registry_id": state["registry_id"],
                         "journal_seq": state["seq"],
                         "journal_tip": state["tip"],
                         "records": state["records"]},
                        ensure_ascii=False, indent=1).encode("utf-8"),
                    MARKER_NAME: json.dumps(
                        {"format": STATE_FORMAT,
                         "state_file": STATE_NAME,
                         "registry_id": state["registry_id"]},
                        ensure_ascii=False).encode("utf-8"),
                    BACKUP_META_NAME: json.dumps(
                        meta, ensure_ascii=False,
                        indent=1).encode("utf-8"),
                }
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
        if _snapshot_hook is not None:
            _snapshot_hook()
        # (2) The destination lock is held from here through
        # publication completion; staging is created inside
        # the lock, after the binding and consistency checks
        # (F030-03 steps 2-5, in _publish_generation_locked).
        lock_file = self._backup_lock_file(backup_dir)
        try:
            block = open(lock_file, "a+")
        except OSError as exc:
            raise StateRestoreError(
                "backup destination lock %s could not be "
                "opened (%s); publication is refused before "
                "anything is written (F032)"
                % (lock_file, exc))
        with block:
            fcntl.flock(block, fcntl.LOCK_EX)
            try:
                gen_dir = self._publish_generation_locked(
                    backup_dir, components, meta, _publish_hook,
                    _witness_hook)
            finally:
                fcntl.flock(block, fcntl.LOCK_UN)
        return gen_dir / STATE_NAME

    def _publish_generation_locked(self, backup_dir, components,
                                   meta, publish_hook,
                                   witness_hook=None):
        """Publish a verified snapshot as the next generation
        under the backup root (the per-destination lock must be
        held) -- F024-02, reordered by F026-01, restructured by
        F030-03/F030-05.

        Steps, in order (her F030-03 recommended order, with
        the truncation in her text reconstructed
        conservatively as staging -> probe -> witness ->
        rename -> CURRENT, the long-standing publication
        order): the backup root FD is opened ONCE and held
        for the whole publication (F030-05); the published
        set is loaded and verified in a single read pass
        (F030-01); the root binding is checked against the
        publisher (F029/F030-03); residue is recorded; the
        anti-rollback rules are applied; the rename probe
        runs on the held FD; staging is created INSIDE the
        root and the component bodies are written and
        verified there; the high-water witness is updated to
        claim the new generation; staging is renamed to its
        final generation name through the held FD; CURRENT
        is updated LAST, atomically.

        Anti-rollback, mirroring restore()'s rule: if CURRENT
        names a verified set of the SAME registry with a HIGHER
        meta generation, publishing an older set is refused
        (StateRestoreError) and CURRENT is left untouched. If
        the CURRENT set fails validation, publishing is refused
        with StateCorruptedError instead of paving over it: a
        published backup that no longer verifies is a
        corruption signal for a human, not a vacancy to fill
        silently. Old generations are NEVER deleted or moved
        here; retention is a separate explicit operation.

        F025-02/F026-01: the load enforces the full
        CURRENT/witness contract, including rule (i) (a
        final-named generation beyond the witness refuses the
        publish), so a CURRENT and witness rolled back
        TOGETHER stop the publish here too. The generation
        number is strictly the witness's number + 1 (1 for a
        virgin root): after the load passes, no final-named
        directory above the witness can exist, so that number
        is collision-free by contract, not by scan; the
        existence check below is a defensive restatement. A
        crash between the witness update and the CURRENT
        update leaves a detectable contradiction -- Fail
        Closed on the next access, never silently repaired;
        the human procedure in the module docstring resolves
        it. _witness_hook is a test-only seam at exactly that
        first boundary (after the witness update, before the
        rename); _publish_hook remains the seam after the
        rename, before the CURRENT update.

        [SUPERSEDED -- history only (F030-06)] F027-01: a
        same-filesystem guard (_check_backup_filesystem) was
        repeated here as the first act under the destination
        lock. That guard was REMOVED by F028-01 and has no
        call sites; this note is retained as history.

        F028-01: the guard's replacement is
        _probe_backup_rename(), still provably before the
        witness update: the probe performs the very operation
        publication is about to depend on -- a directory
        rename inside the root, through the root's own
        directory descriptor -- and any failure refuses the
        publish with the destination untouched. Since
        F030-05 the probe and the publication rename share
        the ONE root FD opened at the top of this method.

        F029/F030-03: before even the probe -- and before
        staging exists -- the root's binding is checked
        (_check_root_binding) on the single load's verified
        bytes: the witness and CURRENT must name THIS
        registry, not merely agree with each other. A root
        bound to another registry refuses the publish with
        StateRestoreError and the destination untouched, and
        none of the publisher's component bytes have entered
        the root at that point, in the crash case as in the
        clean case.

        F030-05 boundary (what remains path-based, and why):
        the witness and CURRENT are written with the atomic
        file writers (temp file + rename + directory fsync)
        by PATH, not through root_fd. Those writes are
        single-file renames within one directory (the root,
        resp. its parent), so they do not depend on the
        root's directory identity the way the cross-entry
        operations did; and the F025-03 fsync-order evidence
        is stated in terms of those path writes. The
        operations whose correctness turned on WHICH
        directory they hit -- probe, staging creation and
        writes, component verification reads, the
        generation scan, residue scan, and the publication
        rename -- all go through the held FD. If the root
        path is swapped for another directory mid-publication
        by an external actor, the FD-held operations still
        hit the original directory (no wedge into a wrong or
        empty directory: her _witness_hook repro now either
        completes against the held directory or refuses
        cleanly before the witness update, at the load);
        the two path-based pointer writes would land in the
        swapped-in directory, which the next load detects as
        an inconsistency (witness/CURRENT disagreeing with
        the generations present) and fails closed on. That
        residual is recorded in OPEN_ISSUES; defending the
        pointer writes against a same-path directory swap
        would require an external preservation domain, the
        standing Phase 5 question.

        F031 (pre-submission red-team gate on the F030
        bundle, findings F-RT-1/F-RT-2; mirrors
        ulid_issuance, whose _publish_generation_locked
        docstring carries the full text): (1) publication
        claims ONLY what it validated -- the staged
        re-read's meta must equal the publisher's
        snapshotted meta field for field, any divergence
        refuses with StateCorruptedError BEFORE the
        witness update, and the witness is written from
        the VALIDATED staged meta, not the caller's
        argument. (2) No raw OSError escapes the backup
        load/publish paths: the load's scan stat and
        generation-directory open convert to
        StateCorruptedError, and the publication
        sequence's OS failures (staging build, witness
        write, placement rename, CURRENT write) convert
        to StateRestoreError naming the state the root is
        left in.

        F032 (pre-submission red-team gate on the F031
        bundle, findings F-RT2-01/F-RT2-02; mirrors
        ulid_issuance, whose _publish_generation_locked
        docstring carries the full text, including the
        exact taxonomy coverage statement): (1) the
        post-validation window is closed -- after the
        placement rename and after _publish_hook, the
        placed generation is re-read and compared
        byte-for-byte against the validated staged bytes,
        and any divergence refuses with
        StateCorruptedError BEFORE the CURRENT write
        (the publication-side F022-03 invariant); the
        witness additionally binds the generation's bytes
        via components_sha256 (format
        issuance-backup-high-water/2), verified on every
        load. (2) The backup create/restore entry paths
        (entry directory creation, destination lock
        acquisition, restore target creation) convert OS
        failures to StateRestoreError; _mkdir_persisted
        itself stays unwrapped for the issuer's own state
        paths.
        """
        import shutil
        backup_dir = Path(backup_dir)
        try:
            _mkdir_persisted(backup_dir)
        except OSError as exc:
            raise StateRestoreError(
                "backup root %s could not be created (%s); "
                "publication is refused before the root is "
                "opened and before anything is written "
                "(F032)" % (backup_dir, exc))
        root_fd = _open_dir_fd(backup_dir,
                               "backup root %s" % backup_dir)
        if root_fd is None:
            raise StateCorruptedError(
                "backup root %s vanished before publication"
                % backup_dir)
        staging_name = None
        try:
            # (3)+(4) One load: binding data and the
            # CURRENT/witness consistency verdict come from
            # the same verified bytes (F030-01/F030-03).
            published = self._load_published_set(backup_dir,
                                                 root_fd)
            hw = published["hw"] if published is not None \
                else None
            self._check_root_binding(published, hw,
                                     meta["registry_id"])
            # Residue is recorded before anything else can
            # refuse, so it is available on this instance even
            # when the publish is then refused. The scan runs
            # under the destination lock, and staging is only
            # ever created under that lock, so no LIVE stage
            # can be misreported here (F030-03; see
            # _backup_residue_names for the mechanism and its
            # limit).
            self.last_backup_residue = \
                self._backup_residue_names(backup_dir,
                                           root_fd=root_fd)
            if published is not None:
                emeta = published["meta"]
                if emeta["registry_id"] == meta["registry_id"] \
                        and emeta["generation"] > \
                        meta["generation"]:
                    raise StateRestoreError(
                        "backup root %s already publishes a "
                        "verified backup of generation %d, "
                        "newer than the staged generation %d; "
                        "refusing to roll the backup back "
                        "(F023-03/F024-02)"
                        % (backup_dir, emeta["generation"],
                           meta["generation"]))
                if hw["registry_id"] == meta["registry_id"] \
                        and hw["journal_seq"] > meta["generation"]:
                    raise StateRestoreError(
                        "backup root %s: the high-water record "
                        "proves this registry was already "
                        "backed up at journal seq %d, newer "
                        "than the staged seq %d; refusing to "
                        "publish a stale backup as new "
                        "(F025-02)"
                        % (backup_dir, hw["journal_seq"],
                           meta["generation"]))
            # Probe on the held FD, before the witness update
            # (F028-01/F030-05).
            _probe_backup_rename(root_fd, backup_dir)
            # The next generation number is the witness's
            # number + 1 (1 for a virgin root) -- collision-
            # free by the load's contract; the existence check
            # is a defensive restatement (F026-01).
            number = 1 if hw is None else \
                hw["generation_number"] + 1
            gen_name = _generation_name(number)
            if gen_name in os.listdir(root_fd):
                raise StateCorruptedError(
                    "backup root %s: %s already exists "
                    "although the high-water record claims "
                    "publication only up to generation %d -- "
                    "Fail Closed (F026-01)"
                    % (backup_dir, gen_name,
                       0 if hw is None
                       else hw["generation_number"]))
            # (5) Staging INSIDE the root, created only now --
            # after lock, binding and consistency -- and the
            # component bodies are written and verified there
            # (F030-03). A crash from here on can leave this
            # staging as residue, but it is the PUBLISHER's
            # own staging in its OWN root, never a foreign
            # registry's bytes in someone else's.
            staging_name = ".backup-stage-%d-%s" % (
                os.getpid(), secrets.token_hex(4))
            try:
                os.mkdir(staging_name, dir_fd=root_fd)
                os.fsync(root_fd)
                stage_fd = os.open(
                    staging_name,
                    os.O_RDONLY | os.O_DIRECTORY
                    | os.O_NOFOLLOW,
                    dir_fd=root_fd)
                try:
                    for name in self._BACKUP_COMPONENTS:
                        fd = os.open(
                            name,
                            os.O_WRONLY | os.O_CREAT
                            | os.O_EXCL,
                            0o644, dir_fd=stage_fd)
                        try:
                            view = memoryview(components[name])
                            while view:
                                written = os.write(fd, view)
                                view = view[written:]
                            os.fsync(fd)
                        finally:
                            os.close(fd)
                    os.fsync(stage_fd)
                    # Verify the set AS WRITTEN: re-read the
                    # staged bytes through the safe-read path
                    # and run the full backup validation on
                    # them. A set that fails here is never
                    # published, and success is never
                    # reported for it.
                    staged = {}
                    for name in self._BACKUP_COMPONENTS:
                        data = _safe_read_bytes_at(
                            stage_fd, name,
                            "staged backup %s/%s"
                            % (staging_name, name))
                        if data is None:
                            raise StateCorruptedError(
                                "staged backup %s has no %s"
                                % (staging_name, name))
                        staged[name] = data
                    staged_meta, _staged_snapshot = \
                        self._validate_backup_components(
                            staged, backup_dir / staging_name)
                finally:
                    os.close(stage_fd)
            except OSError as exc:
                raise StateRestoreError(
                    "backup root %s: the staged set could "
                    "not be built or re-read (%s); "
                    "publication is refused BEFORE the "
                    "witness update, with the witness, "
                    "CURRENT and every published generation "
                    "untouched (F031)" % (backup_dir, exc))
            # F031 (gate finding F-RT-2): the validated
            # staged meta must be the publisher's OWN meta,
            # field for field. Until F031 the validation
            # result was discarded and the witness was
            # written from the caller's meta argument: a
            # swap of the staged bytes between the staged
            # writes and this re-read (a non-protocol writer
            # inside the root during publication) published
            # claims that did not match the published bytes
            # -- silently, for a created_at-only swap; as an
            # unrestorable generation whose witness claimed
            # another tip, for a full alternate-set swap.
            # Publication may claim ONLY what it validated:
            # any divergence means the staged bytes are not
            # the publisher's set, whatever their internal
            # consistency, and the publish is refused here,
            # before the witness update.
            if staged_meta != meta:
                divergent = sorted(
                    field for field
                    in set(staged_meta) | set(meta)
                    if staged_meta.get(field)
                    != meta.get(field))
                raise StateCorruptedError(
                    "staged backup %s in %s: the set that "
                    "was written and validated diverges "
                    "from the set this registry snapshotted "
                    "in field(s) %s; the staged bytes are "
                    "not the publisher's set -- refusing "
                    "BEFORE the witness update, nothing "
                    "published (F031)"
                    % (staging_name, backup_dir,
                       ", ".join(divergent)))
            # Publication order (F026-01): the witness claims
            # the new generation FIRST, while the set is still
            # under its staging name; only then is the set
            # renamed to its final generation name (through
            # the held FD, same directory); CURRENT flips
            # LAST. The witness is written from staged_meta
            # -- the meta OF THE VALIDATED STAGED BYTES --
            # never from the caller's argument (F031). The
            # three writes of the publication sequence are
            # wrapped (F031, gate finding F-RT-1): a raw
            # OSError never escapes the publish path; each
            # failure is a StateRestoreError naming the
            # state the root is left in.
            try:
                self._write_high_water(backup_dir, number,
                                       staged_meta, staged)
            except OSError as exc:
                raise StateRestoreError(
                    "backup root %s: the high-water witness "
                    "could not be written (%s); publication "
                    "is aborted and nothing further is "
                    "published by this call -- the next load "
                    "re-verifies the root and fails closed "
                    "on any inconsistency (F031)"
                    % (backup_dir, exc))
            if witness_hook is not None:
                witness_hook()
            try:
                os.rename(staging_name, gen_name,
                          src_dir_fd=root_fd,
                          dst_dir_fd=root_fd)
                staging_name = None
                os.fsync(root_fd)
            except OSError as exc:
                raise StateRestoreError(
                    "backup root %s: the verified staged "
                    "set could not be placed as %s (%s); "
                    "the witness already claims this "
                    "generation, so the root is in the "
                    "documented witness-ahead state -- Fail "
                    "Closed on the next access, human "
                    "recovery per the module docstring "
                    "(F031)" % (backup_dir, gen_name, exc))
            if publish_hook is not None:
                publish_hook()
            # F032 (gate finding F-RT2-01): the placed
            # generation is re-read through the safe-read
            # path on the held root FD and compared
            # BYTE-FOR-BYTE against the validated staged
            # bytes, AFTER _publish_hook (the last seam
            # before the CURRENT write) -- so a swap in
            # either post-validation window (staging at the
            # witness hook, placed generation at the
            # publish hook: created_at-only, registry_id,
            # or a full internally-consistent alternate
            # set) refuses with StateCorruptedError BEFORE
            # the CURRENT write, leaving CURRENT on the
            # previous generation and the root in the
            # documented witness-ahead state. The
            # publication-side form of the F022-03
            # invariant: no byte a claim describes may
            # change between its verification and the
            # claim's completion. Mirrors ulid_issuance
            # (whose _publish_generation_locked carries the
            # full text, including the recovery procedure).
            try:
                placed_fd = os.open(
                    gen_name,
                    os.O_RDONLY | os.O_DIRECTORY
                    | os.O_NOFOLLOW,
                    dir_fd=root_fd)
            except OSError as exc:
                raise StateCorruptedError(
                    "backup root %s: the placed generation "
                    "%s could not be opened for verification "
                    "(%s); its bytes cannot be proven to be "
                    "the validated staged set -- refusing "
                    "BEFORE the CURRENT update, with CURRENT "
                    "unchanged and the witness already "
                    "claiming this generation (the documented "
                    "witness-ahead state; human recovery per "
                    "the ulid_issuance module docstring) "
                    "(F032)" % (backup_dir, gen_name, exc))
            try:
                placed = self._read_backup_components(
                    placed_fd,
                    "%s/%s" % (backup_dir, gen_name))
            finally:
                os.close(placed_fd)
            if placed != staged:
                divergent = sorted(
                    name for name
                    in set(placed) | set(staged)
                    if placed.get(name) != staged.get(name))
                raise StateCorruptedError(
                    "backup root %s: the placed generation "
                    "%s diverges from the validated staged "
                    "set in component(s) %s; the bytes under "
                    "the final name are not the bytes that "
                    "were verified -- refusing BEFORE the "
                    "CURRENT update, with CURRENT unchanged "
                    "and the witness already claiming this "
                    "generation (the documented witness-ahead "
                    "state; the unverified generation must "
                    "never be flipped to -- human recovery "
                    "per the ulid_issuance module docstring) "
                    "(F032)"
                    % (backup_dir, gen_name,
                       ", ".join(divergent)))
            try:
                _write_file_atomic(backup_dir, CURRENT_NAME,
                                   gen_name + "\n")
            except OSError as exc:
                raise StateRestoreError(
                    "backup root %s: generation %s was "
                    "placed and witnessed but the CURRENT "
                    "pointer could not be written (%s); "
                    "the root is in the documented "
                    "witness-ahead-of-CURRENT state -- Fail "
                    "Closed on the next access, human "
                    "recovery per the module docstring "
                    "(F031)"
                    % (backup_dir, gen_name, exc))
            return backup_dir / gen_name
        finally:
            if staging_name is not None:
                # In-process failure cleanup: only THIS call's
                # own staging is removed. A real crash cannot
                # run this, which is exactly the residue the
                # reporting contract covers.
                shutil.rmtree(backup_dir / staging_name,
                              ignore_errors=True)
                try:
                    os.fsync(root_fd)
                except OSError:
                    pass
            os.close(root_fd)

    @classmethod
    def restore(cls, directory, backup_dir, anchor_path=None,
                _pre_lock_hook=None):
        """Restore an issuer directory from a backup (F020-01).

        Refusals (StateRestoreError): the target still has a live
        state file; the target anchor names a different registry;
        the backup's generation is older than the target anchor's
        high-water mark; or the backup's history does not pass
        through the anchor's exact (seq, tip) point (F021-01 /
        F021-03). An invalid backup raises StateCorruptedError
        before anything is written.

        F021-02 (TOCTOU): no restore permission is decided by
        pre-lock checks. The backup is validated read-only first;
        every fact about the TARGET (state-file presence, marker
        content, live journal consistency with the backup, anchor
        registry_id / seq / tip) is re-verified AFTER the target
        directory lock is acquired. _pre_lock_hook is a test-only
        seam for injecting a competing initialization into the
        check-to-lock window.

        F022-03: the backup is read ONCE into memory and validated
        as bytes; the restore writes THOSE bytes (never a second
        read of the backup). The commit is staged and atomic on
        failure: verified bytes are staged inside the target
        directory, renamed into place, and any failure during the
        commit rolls the target (and the anchor) back to its exact
        pre-restore bytes -- no half-written state set remains.

        F023-03: the single read runs under the per-destination
        backup lock (see _backup_lock_file), so the set read is
        one complete published generation even while another
        create_backup() is publishing.

        F024-02: backup_dir is the backup ROOT; the set read is
        exactly the generation its CURRENT pointer names (stray
        generation directories not named by CURRENT are ignored).

        F024-01: a target that shows evidence of a previous
        initialization (marker or journal present) but whose
        recovery anchor is MISSING is refused: its live state
        cannot be verified as the latest, and restore does not
        paper over an anchor loss. Recovery from that state
        requires human confirmation.

        F030-01: the backup read is the single load
        (_load_published_set): CURRENT, the witness and the
        generation's components are read exactly once, the
        same bytes are verified against the witness, and
        the commit writes those bytes. The pre-F030 double
        read is gone. Mirrors ulid_issuance.

        F032 (pre-submission red-team gate on the F031
        bundle, finding F-RT2-02; mirrors ulid_issuance):
        the restore entry seams are inside the taxonomy --
        the backup-root parent creation, the destination
        lock acquisition and the target directory
        creation convert OS failures to StateRestoreError
        (the gate's measured shape: a regular file as a
        parent component of the restore target leaked a
        raw NotADirectoryError). The single load
        additionally verifies the components digest the
        witness bound at publication (F-RT2-01).
        """
        directory = Path(directory)
        backup_dir = Path(backup_dir)
        if anchor_path is None:
            name = directory.name or "registry"
            anchor_path = directory.parent / \
                (name + ".revision-anchor.json")
        _check_anchor_location(directory, anchor_path)
        probe = cls.__new__(cls)
        probe.dir = directory
        probe.path = directory / STATE_NAME
        probe.marker = directory / MARKER_NAME
        probe.journal = directory / JOURNAL_NAME
        probe.anchor = Path(anchor_path)
        probe._cache = None
        # F022-03: single read of every backup component; all
        # validation and all restore writes use these bytes.
        # F023-03: the read runs under the per-destination backup
        # lock, so a concurrent create_backup() publish cannot
        # swap the published set between the component reads --
        # restore always reads ONE complete published generation.
        # F024-02: the components come from the generation
        # directory CURRENT names, resolved under the same lock.
        # F025-02: resolution verifies CURRENT against the
        # independent high-water record first, so a rolled-back
        # CURRENT is refused here even though the destination is
        # brand new.
        # F026-01: resolution also enforces rule (i) -- a
        # final-named generation beyond the witness (CURRENT
        # and the witness rolled back together, the newer
        # directory left in place) refuses the restore too.
        # F032 (gate finding F-RT2-02): the restore entry's
        # directory creation and lock acquisition are inside
        # the taxonomy, per case. Mirrors ulid_issuance.
        try:
            _mkdir_persisted(backup_dir.parent)
        except OSError as exc:
            raise StateRestoreError(
                "backup root %s: its parent directory could "
                "not be prepared (%s); restore is refused "
                "before anything is read or written (F032)"
                % (backup_dir, exc))
        lock_file = probe._backup_lock_file(backup_dir)
        try:
            block = open(lock_file, "a+")
        except OSError as exc:
            raise StateRestoreError(
                "backup destination lock %s could not be "
                "opened (%s); restore is refused before "
                "anything is read or written (F032)"
                % (lock_file, exc))
        with block:
            fcntl.flock(block, fcntl.LOCK_EX)
            try:
                # F030-01: ONE load pass. The root FD is opened
                # once (the F030-05 discipline on the read
                # side), and CURRENT, the witness and the
                # generation's four components are each read
                # exactly once through the safe-read path
                # (F030-02); the SAME bytes are verified
                # against the witness inside
                # _load_published_set. Everything below uses
                # those bytes and the backup is never read
                # again, so a post-load substitution -- even
                # a same-registry, same-seq, different-tip
                # alternate history -- cannot reach the
                # destination: a substitution in place BEFORE
                # the load is refused by the load itself (its
                # tip disagrees with the witness), and one
                # after the load cannot change the bytes
                # restore writes (F022-03).
                root_fd = _open_dir_fd(
                    backup_dir, "backup root %s" % backup_dir)
                if root_fd is None:
                    if probe._read_high_water(backup_dir) \
                            is not None:
                        raise StateLostError(
                            "backup root %s is missing but "
                            "its high-water record survives; "
                            "the published state cannot be "
                            "proven -- Fail Closed, human "
                            "confirmation required "
                            "(F025-02/F030-01)" % backup_dir)
                    raise StateCorruptedError(
                        "backup root %s has no CURRENT "
                        "pointer; no backup has been "
                        "published there" % backup_dir)
                try:
                    published = probe._load_published_set(
                        backup_dir, root_fd)
                    if published is None:
                        raise StateCorruptedError(
                            "backup root %s has no CURRENT "
                            "pointer; no backup has been "
                            "published there" % backup_dir)
                    components = published["components"]
                    meta = published["meta"]
                    snapshot = published["snapshot"]
                    gen_dir = backup_dir / published["gen_name"]
                    # F026-01 rule (iii): staging-named
                    # residue is reported on the restored
                    # instance, never deleted automatically.
                    # The scan runs under the destination
                    # lock, so no live stage can be
                    # misreported (F030-03).
                    residue = probe._backup_residue_names(
                        backup_dir, root_fd=root_fd)
                finally:
                    os.close(root_fd)
            finally:
                fcntl.flock(block, fcntl.LOCK_UN)
        backup_lines = components[JOURNAL_NAME] \
            .decode("utf-8").splitlines()
        try:
            _mkdir_persisted(directory)
        except OSError as exc:
            raise StateRestoreError(
                "restore target %s could not be created "
                "(%s); the destination environment refuses "
                "the restore before anything is written "
                "(F032)" % (directory, exc))
        if _pre_lock_hook is not None:
            _pre_lock_hook()
        lock_path = directory / LOCK_NAME
        with open(lock_path, "a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                # --- F021-02: re-verify the TARGET under the lock.
                if probe.path.exists():
                    raise StateRestoreError(
                        "restore target %s still has a live state "
                        "file; refusing to overwrite existing state "
                        "(F020-01/F021-02)" % directory)
                if not probe.anchor.exists() and \
                        (probe.marker.exists() or
                         probe.journal.exists()):
                    # F024-01: the target was initialized before
                    # (marker/journal evidence) but its external
                    # witness is gone; whether its live journal
                    # is the latest history is unverifiable, and
                    # restore must not launder that loss.
                    raise StateRestoreError(
                        "restore target %s was initialized before "
                        "but its recovery anchor is missing; its "
                        "live state cannot be verified as the "
                        "latest history -- human confirmation is "
                        "required (F024-01)" % directory)
                if probe.marker.exists():
                    marker = _read_marker_file(
                        probe.marker, str(probe.marker))
                    if marker["registry_id"] != meta["registry_id"]:
                        raise StateRestoreError(
                            "restore target %s was initialized for "
                            "registry %s, not the backup's registry "
                            "%s; refusing (F021-02)"
                            % (directory, marker["registry_id"],
                               meta["registry_id"]))
                if probe.journal.exists():
                    with probe.journal.open(encoding="utf-8") as f:
                        live_lines = f.readlines()
                    live_id, live_seq, live_tip, _ = \
                        _replay_journal(live_lines,
                                        str(probe.journal))
                    if live_id != meta["registry_id"] or \
                            meta["generation"] < live_seq or \
                            _tip_at_seq(backup_lines, live_seq,
                                        str(gen_dir)) != live_tip:
                        raise StateRestoreError(
                            "restore target %s holds a live journal "
                            "whose history the backup does not "
                            "extend; refusing to replace it "
                            "(F021-02)" % directory)
                anchor = probe._read_anchor()
                if anchor is not None:
                    if anchor["registry_id"] != meta["registry_id"]:
                        raise StateRestoreError(
                            "backup belongs to registry %s but the "
                            "target anchor names %s; refusing"
                            % (meta["registry_id"],
                               anchor["registry_id"]))
                    if meta["generation"] < anchor["seq"]:
                        raise StateRestoreError(
                            "backup generation %d is older than "
                            "the target anchor's high-water mark "
                            "%d; restoring it would roll revision "
                            "counters back (F020-01)"
                            % (meta["generation"], anchor["seq"]))
                    if _tip_at_seq(backup_lines, anchor["seq"],
                                   str(gen_dir)) != anchor["tip"]:
                        raise StateRestoreError(
                            "backup history does not pass through "
                            "the target anchor's (seq %d, tip); "
                            "refusing an alternate history "
                            "(F021-01)" % anchor["seq"])
                # --- F022-03: staged commit with rollback.
                probe._commit_restore(components, snapshot)
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
        restored = cls(directory, anchor_path=anchor_path)
        restored.backup_residue = residue
        return restored

    def _commit_restore(self, components, snapshot):
        """Write the verified backup bytes into this instance's
        directory (target lock must be held) -- F022-03.

        Stages journal/snapshot/marker in a staging subdirectory
        of the target directory, fsyncs, then renames them into
        place and advances the anchor. On ANY failure the target
        files and the anchor are restored to their exact
        pre-commit bytes (files that did not exist are removed),
        so the destination is never left half-written.
        """
        import shutil
        targets = (JOURNAL_NAME, STATE_NAME, MARKER_NAME)
        pre = {}
        for name in targets:
            path = self.dir / name
            pre[name] = path.read_bytes() if path.exists() else None
        anchor_pre = self.anchor.read_bytes() \
            if self.anchor.exists() else None
        staging = self.dir / (".restore-stage-%d" % os.getpid())
        try:
            if staging.exists():
                shutil.rmtree(staging)
            staging.mkdir()
            for name in targets:
                staged = staging / name
                with staged.open("wb") as f:
                    f.write(components[name])
                    f.flush()
                    os.fsync(f.fileno())
            _fsync_dir(staging)
            for name in targets:
                os.replace(staging / name, self.dir / name)
            _fsync_dir(self.dir)
            state = {"registry_id": snapshot["registry_id"],
                     "seq": snapshot["journal_seq"],
                     "tip": snapshot["journal_tip"],
                     "records": snapshot["records"]}
            self._write_anchor(state)
        except BaseException:
            # Roll back to the exact pre-restore state.
            for name in targets:
                path = self.dir / name
                if pre[name] is None:
                    if path.exists():
                        path.unlink()
                else:
                    _write_bytes_atomic(self.dir, name, pre[name])
            if anchor_pre is None:
                if self.anchor.exists():
                    self.anchor.unlink()
                    _fsync_dir(self.anchor.parent)
            else:
                _write_bytes_atomic(self.anchor.parent,
                                    self.anchor.name, anchor_pre)
            raise
        finally:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
                _fsync_dir(self.dir)

    # --------------------------------------------------------- API --

    def issue(self, record_id, body_sha256=None):
        """Issue and durably consume the next revision for a record.

        The value is consumed at issuance time: if the caller's store
        operation later fails, the gap simply remains (D4 allows gaps;
        rollback is forbidden).

        F020-04: a DELETED record is terminal -- issue() raises
        DeletedRecordError. Phase 1 has no re-registration API.

        F021-04: record_id is validated (non-blank string) BEFORE
        any journal append; invalid input raises ValueError and
        leaves the journal byte-identical.

        F-RT-8: body_sha256, when given, binds the issuance to
        the body it is issued FOR: the issue event records it,
        and issue_binding() later proves it from the journal.
        It must be a SHA-256 hex string; anything else raises
        ValueError BEFORE any journal append, exactly like an
        invalid record_id. When omitted, the issuance is
        UNBOUND (the pre-F-RT-8 shape): the number is consumed
        and counted, but no body proof exists for it, and a
        consumer that needs body proof must Fail Closed.
        """
        _validate_record_id(record_id)
        if body_sha256 is not None and \
                (not isinstance(body_sha256, str) or
                 _HEX64_RE.fullmatch(body_sha256) is None):
            raise ValueError(
                "body_sha256 must be a SHA-256 hex string; "
                "rejected before any journal append (F-RT-8): "
                "%r" % (body_sha256,))

        def _do(state, emit):
            entry = state["records"].setdefault(
                record_id, {"last_issued": 0, "deleted": False})
            if entry["deleted"]:
                raise DeletedRecordError(
                    "record %r is deleted; deletion is terminal "
                    "and issue() refuses (F020-04)" % (record_id,))
            value = entry["last_issued"] + 1
            payload = {"record_id": record_id, "value": value}
            if body_sha256 is not None:
                payload["body_sha256"] = body_sha256
            emit("issue", **payload)
            entry["last_issued"] = value
            return value
        return self._locked(_do)

    def issue_binding(self, record_id, value):
        """The body binding the JOURNAL proves for one issuance
        (F-RT-8): the body_sha256 recorded when (record_id,
        value) was issued, served from journal-verified replay
        only (F022-02 discipline, read inside the lock).

        Returns None in BOTH of these cases, which a caller
        needing body proof must treat identically -- as NOT
        proven, never as a match:

          * the journal holds no issue event for
            (record_id, value) at all;
          * the issue event is a legacy UNBOUND issuance
            (issued before body binding existed, or issued
            without one).

        A non-blank-string record_id contract applies as in
        issue() (F021-04): invalid input raises ValueError.
        """
        return self.issue_bindings(record_id).get(value)

    def issue_bindings(self, record_id):
        """All journal-proven issuance bindings for a record
        (F-RT-8): {revision_value: body_sha256 or None},
        from ONE journal-verified replay inside the lock.
        A revision issued without a binding (legacy) maps
        to None -- present as a number, unproven as a body.
        Revisions never issued are absent from the dict.
        """
        _validate_record_id(record_id)

        def _do(state, emit):
            with self.journal.open(encoding="utf-8") as f:
                lines = f.readlines()
            _replay_journal(lines, str(self.journal))
            out = {}
            for raw in lines:
                if not raw.strip():
                    continue
                event = json.loads(raw)
                if event.get("type") == "issue" and \
                        event.get("record_id") == record_id:
                    out[event["value"]] = \
                        event.get("body_sha256")
            return out
        return self._locked(_do)

    def last_issued(self, record_id):
        """The record's counter from JOURNAL-VERIFIED state only
        (F022-02) -- never from an unverified snapshot."""
        entry = self._verified_records().get(record_id)
        return entry["last_issued"] if entry else 0

    def mark_deleted(self, record_id):
        """Tombstone the record; its revision counter is preserved
        and issuance for it is closed permanently (F020-04).

        F021-04: same input contract as issue() -- a non-blank
        string record_id, validated before any journal append.
        """
        _validate_record_id(record_id)

        def _do(state, emit):
            entry = state["records"].setdefault(
                record_id, {"last_issued": 0, "deleted": False})
            if not entry["deleted"]:
                emit("delete", record_id=record_id)
                entry["deleted"] = True
            return True
        return self._locked(_do)

    def is_deleted(self, record_id):
        """Deletion state from JOURNAL-VERIFIED state only
        (F022-02) -- never from an unverified snapshot."""
        entry = self._verified_records().get(record_id)
        return bool(entry and entry["deleted"])

    def history(self):
        """The verified issuance history: (seq, type, record_id,
        value) tuples replayed from the journal. Evidence use.

        F022-02: the journal is read and replayed INSIDE the
        issuance lock, so a concurrent append cannot tear the read
        between verification and use.
        """
        def _do(state, emit):
            with self.journal.open(encoding="utf-8") as f:
                lines = f.readlines()
            _replay_journal(lines, str(self.journal))
            events = []
            for raw in lines:
                if not raw.strip():
                    continue
                event = json.loads(raw)
                events.append((event["seq"], event["type"],
                               event.get("record_id"),
                               event.get("value")))
            return events
        return self._locked(_do)
