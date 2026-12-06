"""D3: monotonic ULID issuance for partial_record_id.

design-review, decision D3 (ACCEPT_WITH_CONDITIONS):
  * ULID, 26 characters, Crockford base32, no prefix.
  * Monotonic ULID generation: strictly increasing within one issuer,
    including within the same millisecond (the random component is
    incremented, never re-drawn, while the timestamp does not move).
  * Library-wide uniqueness is checked before registration; a
    collision means rejection.
  * A deleted ID is never reused (tombstones are kept forever).
  * IDs are never derived from content, classification, or parent.

The registry is a set of files in a caller-chosen directory (lab
only in Phase 1). All mutations hold an exclusive flock and are
written atomically (temp file + os.replace + directory fsync), so
two issuer processes cannot interleave a check-and-register.

F019-04 hardening (design-review audit):
  * First initialization is distinguished from state loss by an
    initialized-marker file. If the marker exists but the state file
    is gone, the registry FAILS CLOSED (StateLostError): it never
    silently re-initializes an empty registry, because that would
    forget every issued ID and tombstone and allow reuse.
  * A corrupt or wrongly shaped state file fails closed too
    (StateCorruptedError); the state format is strictly validated on
    every read.
  * Initialization itself runs under the same flock as mutations, so
    parallel first-initialization cannot race on the temp file.
  * MonotonicULIDIssuer.issue() holds an instance lock across
    candidate generation AND registration, so concurrent calls on one
    issuer return values in strictly increasing order.
  * Writes fsync the parent directory after os.replace, so the
    rename itself is durable, not just the file body.

F020-01 redesign (design-review audit): snapshots alone could
be rolled back by restoring an old backup, forgetting issued IDs.
The registry now keeps, next to the snapshot:

  * an append-only issuance JOURNAL (JSON Lines, hash-chained):
    every issue / delete event is appended and fsynced BEFORE the
    snapshot is rewritten, so the full issuance history survives
    independently of any single snapshot. The snapshot records the
    journal position (seq + tip hash) it reflects; on startup the
    journal is verified and replayed, and any events past the
    snapshot (a crash between journal append and snapshot write)
    are applied -- recovery is idempotent.
  * a recovery ANCHOR outside the state directory (default: a
    sibling file "<dir-name>.ulid-anchor.json"; override with
    anchor_path): it records the registry_id and the high-water
    mark (last journal seq + tip). If the whole state directory --
    state file, marker and journal -- is deleted, the surviving
    anchor proves the registry existed and how far it had issued,
    so a fresh empty registry is NEVER silently started
    (StateLostError). If live state is ever OLDER than the anchor's
    high-water mark, that is a rollback and issuance stops.
  * backups carry a generation (= journal seq), the journal tip and
    the registry_id, and are fully validated (marker presence,
    journal chain, replay == snapshot) before restore writes
    anything. restore() REFUSES to overwrite an existing state,
    refuses a backup whose registry_id does not match the target
    anchor, and refuses a backup older than the anchor's high-water
    mark. Issuance resumes only from a state whose complete history
    the journal can reconstruct; anything else stays UNAVAILABLE
    (StateLostError / StateCorruptedError).

Residual limit (OPEN_ISSUES, narrowed by F024-01): if the anchor
file is lost TOGETHER with the whole state directory, the loss is
indistinguishable from a brand-new registry. Anchor loss ALONE is
detected and fails closed (F024-01 below). The anchor lives
outside the state directory precisely so that the single-directory
loss the external reviewer reproduced is always detected.

F021 hardening (design-review audit):
  * F021-01: the anchor check now verifies the HISTORY TIP at the
    anchor's seq, not just the seq ordering. Equal seq requires an
    identical tip; a journal that has advanced past the anchor must
    still pass through the anchor's exact (seq, tip) point. A
    same-seq alternate history (different tip) is
    StateCorruptedError, and the anchor is NEVER auto-advanced from
    a journal that fails this check -- the check runs before any
    adoption write, on startup and in restore alike.
  * F021-02: restore() decides NOTHING about the target from
    pre-lock checks. It acquires the target directory lock first,
    then re-verifies under the lock: state-file presence, marker
    content, live journal consistency with the backup, and the
    anchor's registry_id / seq / tip against the backup history.
  * F021-03: a backup's initialized marker is content-validated
    (strict shape + registry_id), not merely presence-checked; an
    anchor_path resolving inside the state directory is rejected
    (ValueError) at construction and at restore; a backup
    generation at the anchor's seq with a different tip is refused.
  * F021-04: the public API validates its inputs BEFORE any journal
    append -- register()/mark_deleted() require a well-formed ULID
    string and raise ValueError otherwise, leaving the journal
    byte-identical. Journal replay enforces the same contract: a
    journaled value the API would have rejected is corruption
    (Fail Closed), never silently accepted. Rationale for the
    replay choice: the journal is written only through this API, so
    a deviation can only mean tampering or a defect, and stopping
    is the safe reading.

F022 hardening (design-review audit):
  * F022-01: the verified-state cache key now covers the anchor's
    FULL identity -- registry_id, seq AND tip. Changing any anchor
    identity field forces a full verification; a registry_id that
    disagrees with the journal is StateCorruptedError, raised
    BEFORE any adoption write, and the anchor is never auto-
    repaired or overwritten on a detected inconsistency.
  * F022-02: the read APIs serve ONLY journal-verified state.
    contains() and history() run under the registry flock and go
    through _load_locked() (snapshot<->journal prefix comparison,
    anchor (seq, tip) point check); a forged snapshot entry that
    the journal does not prove raises StateCorruptedError instead
    of being served as a value. Verification failure on the read
    path is Fail Closed -- no value is returned.
  * F022-03: restore() reads each backup component file exactly
    ONCE into memory, validates THOSE bytes, and writes the
    restore from the same bytes; a post-validation modification of
    the backup cannot affect the restore. The commit is staged:
    the verified bytes are written to a staging directory inside
    the target directory first, then renamed into place, and any
    failure during the commit rolls the target (and the anchor)
    back to its exact pre-restore bytes -- a failed restore never
    leaves a half-written journal/snapshot/marker set behind.

F023 hardening (design-review audit):
  * F023-01: the initialized marker is validated on the NORMAL
    load path too, not only in backups and restores. _load_locked()
    strictly validates the marker's content and cross-checks its
    registry_id against the journal's. Marker handling is now
    fully specified: absent with no state file, no journal and no
    anchor = never initialized (first init proceeds); present but
    the state file is gone = StateLostError; content naming
    another registry, or malformed content, = StateCorruptedError
    and is NEVER repaired. Absent while a state file and journal
    exist is the one repairable case, by design: the journal is
    the primary witness (its init event carries the registry_id)
    and the marker is a secondary one whose unique role is the
    state-file-missing case above; a crash during first
    initialization (journal and snapshot are written before the
    marker) leaves exactly this state. The marker is therefore
    recreated naming the journal-proven registry_id, but ONLY
    after the full verification has passed -- journal chain,
    snapshot prefix match and the anchor's (seq, tip) point
    check -- so a recreated marker can never launder a rollback:
    if any check fails, nothing is written and the load fails
    closed. The marker's file identity is part of the
    verified-state cache key, so a tampered or deleted marker
    also breaks the cache and forces full verification on a live
    instance.
  * F023-02: the cache key identifies the journal, the snapshot
    AND the marker by (st_dev, st_ino, st_size, st_mtime_ns,
    st_ctime_ns, SHA-256 of the bytes). Stat fields alone are not
    an identity -- her repro changed one hash character in the
    journal, kept the size and restored mtime_ns, and the old key
    matched. ctime_ns cannot be reset through utime, but a
    privileged writer can reset it and some filesystems report
    coarse or virtualized timestamps, so the content hash is the
    ground truth and the stat fields are the minimum she required
    on top of it. Cost: one streaming SHA-256 per state file per
    key computation -- strictly cheaper than the full journal
    replay the cache exists to avoid, and exact: a cache hit now
    means the bytes are byte-identical to the verified bytes.
  * F023-03: create_backup() is exclusive and atomic per
    destination. The snapshot is taken under the registry lock as
    before; the backup set is then BUILT in a dedicated staging
    directory (a sibling of the destination, same filesystem),
    fsynced, and VERIFIED as written (the staged bytes are re-read
    and fully validated). Only then, under a per-destination
    flock, is the set PUBLISHED by renaming the staging directory
    onto the destination path -- at every instant the destination
    is either the complete previous set or the complete new set,
    never a mixture of generations. A verified published set of
    the same registry with a HIGHER generation is never rolled
    back: publishing over it is refused (StateRestoreError). An
    existing set that fails validation was never a usable backup
    and is replaced. restore() reads the published set under the
    same per-destination lock, so a publish cannot swap the set
    between its component reads. create_backup() reports success
    only after the published set has been verified.

F024 hardening (design-review audit):
  * F024-01: an INITIALIZED state whose recovery anchor is
    missing is StateLostError -- the anchor is NEVER rebuilt
    from the local journal. The pre-F024 adoption block rebuilt
    a missing anchor from whatever journal was present, which
    laundered a rollback: delete the anchor, roll the journal
    and snapshot back to an older point, and the old history was
    adopted as the latest and re-witnessed by a fresh anchor.
    The journal's hash chain proves internal consistency, not
    recency; recency is exactly what the external anchor
    witnesses. Marker repair (F023-01) is likewise permitted
    ONLY when the anchor exists and its (seq, tip) matches the
    journal exactly. The one legitimate producer of an
    anchorless state set is a crash during FIRST initialization,
    distinguished by an INITIALIZATION-INTENT record persisted
    OUTSIDE the state directory (alongside the anchor) BEFORE
    the first state file is written and cleared when
    initialization completes: recovery from a crashed first init
    is allowed only while the intent exists, names the journal's
    registry, and the journal holds nothing past the init event
    (no completed state ever existed). Once initialization has
    completed, anchor loss is always StateLostError and recovery
    requires HUMAN CONFIRMATION -- the operator procedure is:
    do not delete or edit the remaining state files, do not
    hand-write an anchor; restore from a verified backup into a
    NEW directory after confirming the backup is the latest, and
    retire the anchorless directory. This is deliberately not
    automated.
  * F024-02: backups are published as IMMUTABLE GENERATION
    DIRECTORIES under the backup root (generation-000001,
    generation-000002, ...), each built in staging, fully
    verified, and published by atomically updating a CURRENT
    pointer file (temp file + rename) as the FINAL step. The
    pre-F024 publish moved the previous set aside and renamed
    the new one in -- two renames, not one atomic operation: a
    failure between them left NO backup at the destination path
    at all. Now publishing never deletes or moves old
    generations, and a crash at any publication step leaves the
    previous generation reachable through CURRENT and
    restorable. restore() reads exactly the generation CURRENT
    names, under the destination lock. Retention/pruning of old
    generations is a SEPARATE explicit operation; create_backup
    never prunes.

F025 hardening (design-review audit):
  * F025-01: the initialization-intent mechanism introduced by
    F024-01 is REMOVED. Her repro forged its license: roll the
    journal and snapshot back to genesis, delete the anchor, and
    retro-fit a formally valid intent record, and the genesis
    state was adopted as a fresh initialization with the anchor
    re-created at seq 0 -- the retro-fitted intent proved
    nothing, because nothing inside this threat model can prove
    an intent was really written before initialization rather
    than after a rollback. The simpler of her two options is
    adopted: NO state with journal or marker evidence but no
    anchor is auto-recovered, including a crashed first
    initialization. Such a state is StateLostError (or, for a
    journal-only partial state under a live anchor,
    StateCorruptedError), and recovery is the human-confirmation
    procedure documented under F024-01 above -- deliberately
    still not automated. A stray intent file left by the F024
    implementation is inert: it is never read, never consulted,
    never deleted by this code.
  * F025-02: CURRENT alone no longer proves backup freshness.
    Publication also maintains a HIGH-WATER RECORD outside the
    backup root (a sibling file "<root-name>.published-high-
    water.json", next to the destination lock): registry_id,
    the highest published generation number, and that
    generation's journal seq + tip at backup time, updated
    atomically as part of publication (after the generation
    directory is placed, before CURRENT is flipped). Rules:
    CURRENT missing while generation directories (or the
    high-water record) remain is StateLostError, never a first
    creation; the high-water record missing while generations
    exist is StateLostError; CURRENT naming a generation other
    than the high-water generation, or a generation whose meta
    disagrees with the record, is StateCorruptedError -- Fail
    Closed, never auto-repaired. create_backup computes the
    next generation number from the high-water record (an
    existing-directory scan only guards against collisions with
    unpublished residue) and verifies the witness before
    publishing; restore() verifies the same witness before
    reading, so a rolled-back CURRENT is refused even into a
    fresh destination. When the witness itself is gone and the
    evidence cannot distinguish an unpublished generation from
    a rolled-back pointer, nothing is guessed: Fail Closed and
    the human procedure decides.
  * F025-03: directory creation on the persistence paths is
    itself persisted. _mkdir_persisted() fsyncs the parent of
    every newly created level (and each new level in a chain),
    so a directory ENTRY created by mkdir is durable, not just
    the files later written inside it. It is used for the state
    directory, the backup root and its parent chain, and the
    restore destination. Previously a freshly created backup
    root was fsynced itself, but its entry in its parent was
    never fsynced on the success path -- after a power loss the
    root itself could be gone while its contents had been
    reported durable.

F026 hardening (design-review audit):
  * F026-01: the F025 witness could still be defeated by
    rolling CURRENT and the high-water record back TOGETHER:
    the two files agree with each other at the old point, and
    the surviving generation-000002 directory was treated as
    ignorable unpublished residue, so the rolled-back pair was
    accepted (restore restored the old state; an old-state
    publisher could even publish its stale set as
    generation-000003 while the witness's journal_seq stayed
    at 1). Two files that live in the same preservation domain
    can be rewound together; agreement between them proves
    consistency, not recency. The GENERATION DIRECTORIES
    themselves are the third piece of evidence, and they are
    now part of the verification contract.

    Publication order is REORDERED so the witness claims a
    generation BEFORE that generation becomes visible under
    its final name:
      (1) the new set is built in a staging-named directory
          and the staged bytes are fully verified;
      (2) the high-water witness is updated to claim the new
          generation number together with the staged set's
          journal (seq, tip);
      (3) the staging directory is renamed to its final
          generation-NNNNNN name;
      (4) CURRENT is updated, last.
    A crash before step (2) leaves only staging-named residue
    and the previous generation fully usable. A crash at or
    after step (2) but before step (4) leaves a DETECTABLE
    contradiction (the witness claims a generation CURRENT
    does not name) -- Fail Closed, human recovery below; the
    old generation's files remain on disk, but at that
    boundary "the files remain" is NOT "the old generation is
    restorable": neither restore nor create_backup proceeds.

    Verification contract, enforced by
    _verify_current_witness() on BOTH create_backup and
    restore, before any use. Let W be the witness's generation
    number and C the generation CURRENT names:
      (i)   any directory under a FINAL generation name with
            number > W is a contradiction --
            StateCorruptedError. It is never adopted by
            inference and never treated as residue: a
            final-named directory is evidence that a
            publication happened, and a publication the
            witness does not claim means the pointer/witness
            pair was rewound (or the directory was planted).
      (ii)  W ahead of the actually present final
            generations, or C != W, is likewise a detectable
            contradiction -- Fail Closed (StateCorruptedError;
            a missing CURRENT or a missing witness while
            publication evidence remains stays StateLostError,
            as since F025-02).
      (iii) staging-named residue (".<root>.backup-stage-*"
            siblings of the root) is ignorable for
            correctness but REPORTABLE: create_backup records
            pre-existing residue on the instance as
            last_backup_residue, restore records it on the
            returned instance as backup_residue. Residue is
            never deleted automatically (a create_backup call
            removes only its OWN staging directory when the
            call itself fails in-process, as since F023-03; a
            real crash cannot run that cleanup, which is
            exactly the residue this rule reports).
      (iv)  the published generation is usable exactly when
            C == W, its meta matches the witness's
            (registry_id, journal seq, journal tip), and no
            final-named generation exceeds W.
      (v)   recovery from a contradiction state is a HUMAN
            procedure, deliberately not automated:
            - Witness updated, CURRENT not yet (crash between
              steps (2) and (4)): fully validate the claimed
              generation directory if it exists and check its
              meta (registry_id, journal seq, journal tip)
              equals the witness's recorded values -- and,
              since F032, that the digest of its four
              component files equals the witness's
              components_sha256; if it verifies, flip CURRENT
              to that generation by hand (temp file + rename
              + fsync the root). If the claimed generation
              does NOT verify (the F032 refusal state: the
              placed bytes diverge from the validated set
              the witness was written over), do NOT flip
              CURRENT to it, ever: remove that unverified
              generation directory (it is not evidence of a
              valid publication -- its own bytes disprove
              the claim) and roll the witness back to
              generation W-1 as described below, its
              components_sha256 computed from generation
              W-1's own four component files. If
              the generation directory does not exist (crash
              before step (3)) but the staging directory
              survives and verifies as the witnessed set, the
              operator may rename it into place and flip
              CURRENT. If the staged set is gone too, the
              operator may roll the witness back to generation
              W-1 by hand ONLY after verifying CURRENT still
              names W-1 and that generation's meta equals the
              values being written (taken from that
              generation's backup_meta.json) -- never invent
              witness values.
            - A final-named generation beyond the witness
              (rollback evidence): do NOT delete or renumber
              the newer directories; they are the evidence a
              newer publication existed. Fully validate the
              highest final-named generation; if it verifies,
              restore the witness by hand to that generation
              (its number and its meta's seq + tip) and set
              CURRENT to it, fsyncing both directories. If it
              does not verify, stop: the root stays Fail
              Closed and the decision belongs to the user.
            - CURRENT or the witness missing (StateLostError
              states): never treat the root as a first
              creation; rebuild the missing file by hand from
              a surviving verified generation as above, or
              retire the root and start a NEW root under a
              different name.
            Never, in any recovery: delete generation
            directories to make the numbers agree; edit any
            file inside a generation directory; lower the
            witness without verifying the target generation's
            meta against the exact values being written.

    Residual limit (OPEN_ISSUES item 35, corrected by
    F026-04): the simultaneous rollback her repro needed was
    only the TWO files (CURRENT + witness), not the whole
    parent directory -- and that shape is now detected by
    rule (i) while the newer generation directories survive.
    What remains indistinguishable is an actor or process
    able to rewrite CURRENT and the witness AND remove or
    renumber the newer generation directories consistently,
    so the surviving directory set matches the rewound
    witness exactly. The guarantee therefore holds while at
    least the generation directories themselves survive as
    evidence; an external witness in a separate preservation
    domain (her option B) is a Phase 5 production-design
    question, not a Phase 1 mechanism.

F027 hardening (design-review audit):
  [SUPERSEDED as a description of current behavior
  (F030-06): the st_dev guard described in this
  section was REMOVED by F028-01; the section is
  retained as the record of the F027 round only.]
  * F027-01: the F026 publication order still had one
    environment-dependent wedge. The staging directory is
    built BESIDE the backup root (in the root's parent) and
    published by renaming it INTO the root. If the root
    itself is a mount point on a different filesystem than
    its parent, that rename fails with EXDEV -- and under
    the F026 order it fails AFTER the high-water witness
    update, leaving the witness claiming a generation that
    does not exist, no CURRENT, and no published generation
    at all: permanently Fail Closed, and not by corruption
    but by configuration (her repro, both issuers). Her
    option A is adopted: the destination configuration is
    refused BEFORE anything is written. create_backup
    creates the root via _mkdir_persisted() and then
    _check_backup_filesystem() compares the st_dev of the
    root with the st_dev of the root's parent -- the two
    endpoints of the final rename. A mismatch raises
    StateRestoreError before the snapshot is even taken;
    _publish_generation_locked() repeats the same check
    under the destination lock, immediately before the
    witness update, so the guard holds at the point of no
    return even if a future caller reaches publication by
    another route. A refusal writes nothing: the witness,
    CURRENT and every generation are exactly as they were,
    and the call is retryable once the backup is pointed
    at a destination on the same filesystem as its parent.
    (Her option B -- staging inside the root -- was not
    taken: it changes the residue-detection scope for a
    configuration that can instead be refused outright.)
    Rename audit (F027-01): every other os.replace in this
    module moves a file WITHIN one directory -- the atomic
    writers (_write_file_atomic / _write_bytes_atomic:
    state, marker, anchor, high-water witness, CURRENT)
    create their temp file in the target's own directory,
    and restore's commit staging lives inside the target
    directory it renames into -- so no other rename can
    cross filesystems. The publication rename audited
    above is the only cross-directory rename in the
    module. revision_issuance.py is identical in this
    respect.

F028 hardening (design-review audit):
  * F028-01: the F027 guard answered the wrong question.
    st_dev equality states that the two rename endpoints
    are on the same DEVICE; it does not state that a
    rename between them is possible. Per rename(2), a
    rename that crosses a MOUNT POINT fails with EXDEV
    even when both paths reference the same filesystem --
    e.g. the backup root reached through a bind mount of
    the same device as its parent: st_dev matches, the
    F027 check passes, the witness is updated, and the
    rename then fails exactly as in F027-01, wedging the
    root (her finding, grounded in the Linux manual; no
    real mount is needed to establish the nonconformity).
    Her option B is therefore adopted after all,
    REPLACING option A:
      - The staging directory is built INSIDE the backup
        root (backup_dir/.backup-stage-*), beside the
        generation directories and CURRENT, and
        publication renames it to its final generation
        name WITHIN the same directory, via a
        dir_fd-relative rename (os.rename with
        src_dir_fd/dst_dir_fd on the root's own
        descriptor). A same-directory rename cannot cross
        a mount point by construction, so the EXDEV class
        is removed for every mount topology of the root
        itself -- different filesystem, bind mount, or
        plain subdirectory alike. In the configurations
        her F028 table lists as "refuse before the
        witness update", publication now SUCCEEDS instead:
        the wedge those rows guard against cannot form,
        which satisfies the underlying safety property by
        the stronger route. Refusal is preserved for the
        one remaining case -- the rename path proving
        unperformable at all (next bullet).
      - Belt-and-braces probe: _publish_generation_locked
        runs _probe_backup_rename() as its first act under
        the destination lock, BEFORE the witness update:
        a probe directory is created inside the root,
        renamed within the root through the same
        dir_fd-relative mechanism publication itself will
        use, fsynced, and removed. Any failure raises
        StateRestoreError before the witness, CURRENT or
        any generation is touched, leaving the destination
        exactly as it was -- retryable. The probe exercises
        the actual operation publication depends on (a
        directory rename inside the root), not a proxy
        property like st_dev; the statx() mount-ID
        alternative she mentioned is not needed, because
        with staging inside the root the mount question
        no longer arises.
      - _check_backup_filesystem() is REMOVED, with both
        call sites: the property it checked is no longer
        load-bearing in either direction, because the
        publication rename's endpoints are now both inside
        the root. The F027 regression tests that asserted
        refusal under a differing st_dev report are
        contract-changed accordingly (see
        test_results.txt); the F027 section above is kept
        as the historical record of that round.
    Consequential updates, as she listed:
      - Residue scope (superseding the LOCATION in F026
        rule (iii); the reporting contract itself is
        unchanged): staging residue now lives INSIDE the
        root, so _backup_residue_names scans the root for
        ".backup-stage-*" and ".backup-probe-*" entries.
        It ALSO still reports the pre-F028 sibling form
        (".<root>.backup-stage-*" beside the root): a
        crash of F027-or-earlier code leaves residue in
        that form, and reporting must cover what earlier
        code can actually have left behind. The
        generation scan in _verify_current_witness only
        fullmatches generation-NNNNNN names, so staging
        and probe entries inside the root are never
        mistaken for generations (regression-tested).
        Reporting surfaces are unchanged
        (last_backup_residue / backup_residue); residue
        is still never deleted automatically.
      - The root directory is fsynced for the staging
        entry's creation and for the publication rename
        (directory-entry durability inside the root; the
        staging-creation fsync moves from the parent to
        the root together with the staging).
      - The human recovery procedure (F026 section (v))
        is unchanged in substance; read "the staging
        directory" there as the root-internal staging
        directory of this section. A crash between the
        witness update and the CURRENT update still fails
        closed and is resolved by that procedure.
    Rename audit, restated for the new layout: after this
    change NO rename in this module crosses a MOUNT POINT
    -- the property EXDEV actually turns on. The
    publication rename and the probe are same-directory
    (dir_fd-relative), and the atomic writers rename
    within the target's own directory. One rename does
    cross a directory boundary: restore's commit moves
    each verified file from its staging subdirectory
    (.restore-stage-<pid>/, created by restore itself
    inside the target directory) into the target
    directory -- a subdirectory and its parent, on the
    same mount by construction, so it carries no EXDEV
    exposure. (F029 wording correction: the F028 text
    claimed no rename crosses "a directory boundary at
    all", which was over-broad; the load-bearing
    property is the mount point, stated here precisely.)
    revision_issuance.py is identical in this respect.

F029 hardening (pre-submission red team, 2030-01-04):
  * A backup root is bound to its registry. The
    CURRENT/witness verification proved the root's
    records agree WITH EACH OTHER, but never compared
    them against the PUBLISHING registry -- so a second
    registry pointed at the same root published
    silently: the witness was overwritten to name the
    second registry at the next generation number, the
    first registry's generations were orphaned, and a
    restore of the root then yielded the second
    registry's state with no error anywhere. The red
    team found this BEFORE submission (the gate working
    as intended); it is fixed in this round.
    _publish_generation_locked() now runs
    _check_backup_root_binding() as its first act --
    before the rename probe and before any witness or
    CURRENT write: a witness or a CURRENT generation
    naming a different registry refuses the publish
    (StateRestoreError) with the destination untouched
    and the call retryable into the publisher's own
    root. A virgin root binds to its first publisher.
    Restore never writes the witness or CURRENT, so the
    publish path is the only place the binding needs
    enforcing; the red-team report is preserved in
    evidence_f029/red_team_report_f028.md.

F030 hardening (design-review full-surface audit):
  * F030-01 (CRITICAL): restore()'s double read is
    ELIMINATED. The pre-F030 path resolved the published
    set through _verify_current_witness() -- which read
    CURRENT, the witness and the generation's components
    to verify them -- and then RE-READ the same generation
    directory for the actual restore, validating the
    second read only for internal consistency, never
    against the witness. Swapping the generation's four
    files for an alternate history (same registry_id, same
    journal seq, DIFFERENT tip) between the two reads
    restored the alternate history while the witness still
    pointed at the original: the F022-03 same-bytes
    contract, broken by a later refactor (her repro, both
    issuers). _verify_current_witness(), _read_current()
    and _resolve_backup_set() are replaced by
    _load_published_set(): ONE pass that reads CURRENT,
    the witness and the four components exactly once each
    (through the F030-02 safe-read path, on a held root
    FD), verifies THOSE bytes for internal consistency
    AND against the witness (registry_id, seq, tip), and
    hands the verified bytes to the caller. restore()
    writes only those bytes; create_backup() decides only
    from them. There is no second read left to diverge.
  * F030-02 (HIGH): backup inputs had no file-type or
    path discipline: components were read with
    Path.read_bytes() after an exists() check, so a FIFO
    could block the reader indefinitely, a symlink was
    followed silently, and a BROKEN symlink was reported
    by exists() as absent -- weakening the virgin-vs-
    damaged distinction the witness rules depend on. All
    backup inputs (CURRENT, witness, the four components)
    now go through one safe-read path: lstat without
    following (a symlink, broken included, is an anomaly,
    never an absence), non-regular files refused BEFORE
    open (a FIFO can never block), O_NOFOLLOW | O_NONBLOCK
    open, fstat identity against the lstat, a size cap,
    and a post-read fstat comparison that detects a
    mid-read change. Directories (the root, a generation)
    are opened with the same discipline (O_DIRECTORY |
    O_NOFOLLOW); a generation-named entry that is a
    symlink or not a directory is StateCorruptedError.
  * F030-03 (HIGH): the F029 binding check ran only
    inside _publish_generation_locked() -- AFTER
    create_backup had already built the staging directory
    inside the root and written the publisher's journal,
    snapshot, marker and meta into it. A clean refusal
    removed the staging, but a crash in that window left
    a FOREIGN registry's component bytes sitting in the
    owner's root as residue (her repro). Publication now
    follows her recommended order end to end: snapshot
    under the source lock (released); destination lock;
    binding check and CURRENT/witness consistency on the
    single F030-01 load; only then is staging created
    inside the root and the bodies written; and the same
    destination lock is held from staging creation
    through publication completion. A foreign registry is
    refused before any of its bytes enter the root, in
    the crash case as in the clean case. Residue liveness
    follows from the same discipline: staging is only
    ever created under the destination lock and residue
    is only ever scanned under it, so a live publisher's
    stage can never be visible to a scan (see
    _backup_residue_names for the mechanism and its
    limit).
  * F030-04 (MEDIUM): backup meta is now validated with
    strict TYPES (_validate_backup_meta): format/kind
    exact strings; registry_id a non-empty string;
    generation exactly int (bool rejected by the exact-
    type check -- True == 1 had passed -- and float
    likewise); journal_tip exactly 64 hex characters;
    created_at a string parsing as a timezone-aware
    ISO 8601 timestamp (her repro's dict value is
    rejected). Both issuers.
  * F030-05 (recommended, implemented): the backup root
    FD is opened ONCE after the destination lock is
    acquired (O_DIRECTORY | O_NOFOLLOW, lstat/fstat
    identity) and the SAME descriptor serves the probe,
    staging creation and writes, the verification reads,
    the generation and residue scans, and the
    publication rename. The pre-F030 probe opened the
    root, closed it, and the rename re-opened the path:
    swapping the root directory between the two opens
    (her _witness_hook repro) wedged publication into a
    wrong/empty directory. What remains path-based is
    the witness and CURRENT atomic writes (single-file
    renames within one directory; see
    _publish_generation_locked for the reasoning and the
    accepted boundary, recorded in OPEN_ISSUES).
  * F030-06: the F027 sections that described the removed
    st_dev guard as current behavior are marked
    SUPERSEDED where they stand (module docstring,
    create_backup and _publish_generation_locked
    docstrings, both issuers) -- retained as history,
    labeled as history.
  * F030-07: the red-team evidence is packaged to her
    standard from this round on (checklist, harness
    sources, pre-fix and post-fix runs, expected vs
    measured per attack, exception/skip/LIMIT
    distinctions) -- see evidence_f030/ and the
    retroactively assembled F029 material in
    evidence_f030/red_team_f029/.
  * F031 (pre-submission red-team gate on the F030
    bundle; findings F-RT-1 and F-RT-2, both issuers --
    the gate's report and harnesses are packaged in
    evidence_f031/gate/): (F-RT-2) the publish path
    validated the staged set and then DISCARDED the
    result, writing the high-water witness from the
    caller's meta argument -- the one verify/use
    divergence the F030-01 fix had not covered. Staged
    bytes swapped between the staged writes and the
    staged re-read were published under the publisher's
    claims: silently divergent for a created_at-only
    swap, unrestorable for a full alternate-set swap.
    Publication now claims only what it validated: the
    validated staged meta must equal the publisher's
    meta field for field, and the witness is written
    from the validated staged meta. (F-RT-1) the backup
    load/publish paths leaked raw OSError on three
    seams (the generation scan's stat, the generation
    directory's open, the path-based CURRENT write);
    the substance already failed closed, but every
    failure on these paths now surfaces inside the
    documented taxonomy -- StateCorruptedError on the
    load seams, StateRestoreError on the publication
    sequence. See _load_published_set and
    _publish_generation_locked.
  * F032 (pre-submission red-team gate on the F031
    bundle; findings F-RT2-01 and F-RT2-02, both
    issuers -- the gate's report and harnesses are
    packaged in evidence_f032/gate/): (F-RT2-01,
    CRITICAL) the F031 comparison guarded the staged
    re-read, but publication's claim is only settled at
    the CURRENT flip, and the whole window after the
    re-read -- witness write, placement rename, CURRENT
    write -- was unguarded: a swap inside the staging
    directory at the witness hook, or inside the placed
    generation at the publish hook, published divergent
    bytes under a success return (10/10 measured breaks:
    created_at-only, full alternate-set, and
    registry_id-only swaps, both windows, both issuers).
    This was the F022-03 invariant regressing at a new
    seam for the third time; its publication-side form
    is now stated explicitly and enforced structurally:
    NO BYTE THAT A CLAIM (WITNESS / CURRENT / SUCCESS
    RETURN) DESCRIBES MAY CHANGE BETWEEN ITS
    VERIFICATION AND THE CLAIM'S COMPLETION. After the
    placement rename (and after _publish_hook, the last
    seam), the placed generation is re-read through the
    safe-read path and compared byte-for-byte against
    the validated staged bytes; divergence refuses the
    publish with StateCorruptedError BEFORE the CURRENT
    write, leaving the documented witness-ahead state.
    The witness additionally binds the generation's
    bytes (components_sha256 in format
    issuance-backup-high-water/2, verified by
    _load_published_set on every load), so an at-rest
    divergence of a published generation -- a
    created_at-only edit was previously undetectable by
    every load path -- now fails closed everywhere.
    (F-RT2-02, MEDIUM) raw OSError still escaped at the
    directory-creation seam the F031 wrapping did not
    reach: create_backup with a regular file as a root
    parent component (raw FileExistsError) and restore
    with a regular file as a target parent component
    (raw NotADirectoryError). The backup create/restore
    entry paths (entry directory creation, destination
    lock acquisition, restore target creation) are now
    inside the taxonomy as StateRestoreError, and the
    coverage claim is stated exactly, seam by seam, in
    _publish_generation_locked -- no unqualified claim
    remains. See _publish_generation_locked,
    _load_published_set, _validate_high_water and
    _components_digest.
"""
import fcntl
import hashlib
import json
import os
import re
import secrets
import stat
import threading
import time
from datetime import datetime
from pathlib import Path

CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
TIME_BITS = 48
RANDOM_BITS = 80
ULID_LENGTH = 26

STATE_NAME = "ulid_registry.json"
LOCK_NAME = "ulid_registry.lock"
MARKER_NAME = "ulid_registry.initialized"
JOURNAL_NAME = "ulid_registry.journal.jsonl"
STATE_FORMAT = "ulid-registry/2"
ANCHOR_FORMAT = "issuance-anchor/1"
BACKUP_FORMAT = "issuance-backup/1"
BACKUP_META_NAME = "backup_meta.json"
ANCHOR_KIND = "ulid-registry"
CURRENT_NAME = "CURRENT"
GENERATION_PREFIX = "generation-"
HIGH_WATER_FORMAT = "issuance-backup-high-water/2"
HIGH_WATER_SUFFIX = ".published-high-water.json"


class StateLostError(RuntimeError):
    """State needed to prove issuance history is gone or rolled back.

    Fail Closed: issuance stops (UNAVAILABLE) rather than risk
    reissuing an ID or forgetting a tombstone.
    """


class StateCorruptedError(RuntimeError):
    """State, journal, anchor or backup does not match its format."""


class StateRestoreError(RuntimeError):
    """A restore was refused (would overwrite or roll back state)."""


def encode_ulid(timestamp_ms, random_value):
    value = ((timestamp_ms & ((1 << TIME_BITS) - 1)) << RANDOM_BITS) | \
        (random_value & ((1 << RANDOM_BITS) - 1))
    chars = []
    for _ in range(ULID_LENGTH):
        chars.append(CROCKFORD[value & 0x1F])
        value >>= 5
    return "".join(reversed(chars))


def _looks_like_ulid(value):
    return isinstance(value, str) and len(value) == ULID_LENGTH and \
        value[0] in "01234567" and \
        all(c in CROCKFORD for c in value)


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
    ancestor. An already-existing path costs nothing.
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
    is strictly cheaper than the full journal replay (JSON parse
    + hash chain + set reconstruction) the cache exists to
    avoid. A file that changes DURING the read yields a key that
    cannot match a previously stored one (stored keys pair a stat
    with the hash of the bytes that stat described), so a race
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
    directory. An anchor inside it would be lost together with the
    state it is meant to witness, so the configuration is rejected
    outright (ValueError) instead of being silently weakened."""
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
    "registry_id": non-empty str}. Returns the marker dict; raises
    StateCorruptedError on any deviation -- a marker whose content
    cannot be read proves nothing about initialization.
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


def _validate_state(data, source):
    """Strict snapshot-format validation. Returns the snapshot dict;
    raises StateCorruptedError on any deviation."""
    if not isinstance(data, dict) or \
            set(data) != {"format", "registry_id", "journal_seq",
                          "journal_tip", "issued", "tombstones"}:
        raise StateCorruptedError(
            "%s: state must be an object with exactly {format, "
            "registry_id, journal_seq, journal_tip, issued, "
            "tombstones}" % source)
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
    for key in ("issued", "tombstones"):
        entries = data[key]
        if not isinstance(entries, list) or \
                not all(_looks_like_ulid(e) for e in entries):
            raise StateCorruptedError(
                "%s: %s must be a list of ULID strings" % (source, key))
        if len(set(entries)) != len(entries):
            raise StateCorruptedError(
                "%s: %s contains duplicates" % (source, key))
    if set(data["issued"]) & set(data["tombstones"]):
        raise StateCorruptedError(
            "%s: issued and tombstones overlap" % source)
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
    byte strings (F032).

    Framing: for each component name in sorted order, the
    name (UTF-8), a NUL separator, the byte length as an
    8-byte big-endian integer, then the bytes themselves --
    so no two distinct component sets can frame-collide.
    The publisher computes this over the VALIDATED staged
    bytes and binds it into the high-water witness
    (components_sha256); _load_published_set recomputes it
    over the bytes it read and compares. This is what binds
    the meta's created_at -- and every other byte of the
    four components -- to the witness: before F032 the
    witness bound only (registry_id, journal seq, journal
    tip), and the journal chain transitively bound the
    journal, snapshot and marker, but created_at was bound
    by NOTHING, so a created_at-only edit of a published
    generation was undetectable on every load path (gate
    finding F-RT2-01, stronger form).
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
    corruption, never silently ignored.

    F032: the format is issuance-backup-high-water/2. The
    /2 record adds components_sha256 -- the digest of the
    witnessed generation's four component byte strings
    (_components_digest) -- so the witness binds EVERY byte
    of the generation it claims, created_at included, and
    _load_published_set verifies the digest on every load.
    A /1 record (no digest field) is refused by the format
    and key-set checks below, exactly as earlier format
    bumps refused their predecessors: pre-F032 witnesses
    are not migrated implicitly (all Phase 1 state is lab
    synthetic data; a production migration, if ever needed,
    is a separate explicit operation). journal_tip is now
    checked as full lowercase hex, not length only (the
    F030 gate's INFO note; the meta comparison downstream
    already refused forged tips, this makes the witness
    itself strict, matching _validate_backup_meta).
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

    Returns (registry_id, last_seq, tip, issued, tombstones).
    Raises StateCorruptedError on any inconsistency.
    """
    registry_id = None
    prev = None
    seq = -1
    issued, tombstones = set(), set()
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
            ulid = body.get("ulid")
            if not _looks_like_ulid(ulid) or \
                    ulid in issued or ulid in tombstones:
                raise StateCorruptedError(
                    "%s: journal issue event at seq %d is "
                    "inconsistent" % (source, seq))
            issued.add(ulid)
        elif etype == "delete":
            ulid = body.get("ulid")
            if not _looks_like_ulid(ulid) or ulid not in issued:
                raise StateCorruptedError(
                    "%s: journal delete event at seq %d names an "
                    "unissued ID" % (source, seq))
            issued.discard(ulid)
            tombstones.add(ulid)
        else:
            raise StateCorruptedError(
                "%s: unknown journal event type %r at seq %d"
                % (source, etype, seq))
    if registry_id is None:
        raise StateCorruptedError(
            "%s: journal is empty (no init event)" % source)
    return registry_id, seq, prev, issued, tombstones


def _tip_at_seq(lines, seq, source):
    """The journal's hash-chain tip at position `seq` (F021-01).

    Replays the verified prefix; callers compare this against an
    anchor's recorded tip to prove the journal's history passes
    through the anchor's exact point -- same seq, same tip.
    """
    _, _, tip, _, _ = _replay_journal(lines[:seq + 1], source)
    return tip


class ULIDRegistry:
    """Persistent issued/tombstone sets with journal + anchor.

    directory: the state directory (snapshot, marker, journal, lock).
    anchor_path: recovery anchor location; defaults to a sibling of
    the state directory so that deleting the whole directory cannot
    delete the anchor with it (F020-01).
    """

    def __init__(self, directory, anchor_path=None):
        self.dir = Path(directory)
        _mkdir_persisted(self.dir)
        self.path = self.dir / STATE_NAME
        self.marker = self.dir / MARKER_NAME
        self.journal = self.dir / JOURNAL_NAME
        if anchor_path is None:
            name = self.dir.name or "registry"
            anchor_path = self.dir.parent / (name + ".ulid-anchor.json")
        self.anchor = Path(anchor_path)
        _check_anchor_location(self.dir, self.anchor)
        # Verified-state cache: a key that is unchanged since this
        # instance's last FULL verification proves the state is
        # exactly what was verified then. The key covers the
        # anchor's FULL identity (registry_id, seq, tip --
        # F022-01: omitting registry_id let a tampered anchor
        # identity slip past the cache and be silently overwritten
        # with the live values, an auto-repair of a broken witness)
        # and, since F023-01/F023-02, the journal, snapshot and
        # marker each as a _file_identity (stat + content hash):
        # size + mtime_ns alone let a same-size journal edit with
        # a restored mtime pass as "unchanged". Construction
        # always verifies fully (cache starts empty).
        self._cache = None
        # F026-01 rule (iii): staging-named backup residue
        # reported by the most recent create_backup (empty
        # until one runs).
        self.last_backup_residue = []
        self._initialize()

    def _cache_key(self):
        """Identity of everything the verified state depends on.

        (journal identity, snapshot identity, marker identity,
        anchor full identity), each file identity as produced by
        _file_identity. Returns None when the journal cannot be
        read at all, which disables the cache for this call: full
        verification then runs and raises the proper Fail Closed
        error for whatever is broken.
        """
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
                "issued": set(state["issued"]),
                "tombstones": set(state["tombstones"])}

    # ------------------------------------------------ persistence --

    def _write_state(self, state):
        _write_file_atomic(self.dir, STATE_NAME, json.dumps(
            {"format": STATE_FORMAT,
             "registry_id": state["registry_id"],
             "journal_seq": state["seq"],
             "journal_tip": state["tip"],
             "issued": sorted(state["issued"]),
             "tombstones": sorted(state["tombstones"])},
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

        Returns the live state dict, or None if this location has
        never been initialized. Raises StateLostError /
        StateCorruptedError on any loss, rollback or inconsistency.
        Journal events past the snapshot are applied (idempotent
        crash recovery) and the snapshot/anchor are rewritten.
        """
        key = self._cache_key()
        if key is not None and self._cache is not None and \
                self._cache[0] == key:
            return self._copy_state(self._cache[1])
        anchor = self._read_anchor()
        if not self.path.exists():
            if self.marker.exists():
                raise StateLostError(
                    "ULID registry in %s was initialized before but "
                    "its state file is missing; Fail Closed (F019-04)"
                    % self.dir)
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
                # never an automatic adoption.
                if anchor is None:
                    raise StateLostError(
                        "ULID registry in %s has a journal but "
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
                    "ULID registry state directory %s is gone but "
                    "its recovery anchor survives (registry %s, "
                    "high-water seq %d); refusing to start a fresh "
                    "empty registry (F020-01)"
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
        registry_id, jseq, tip, issued, tombstones = \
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
        # Replay the prefix up to the snapshot position and compare.
        _, _, _, prefix_issued, prefix_tombstones = _replay_journal(
            lines[:snapshot["journal_seq"] + 1], str(self.journal))
        if prefix_issued != set(snapshot["issued"]) or \
                prefix_tombstones != set(snapshot["tombstones"]):
            raise StateCorruptedError(
                "%s: snapshot does not match its journal prefix"
                % self.dir)
        state = {"registry_id": registry_id, "seq": jseq, "tip": tip,
                 "issued": issued, "tombstones": tombstones}
        if anchor is not None:
            if anchor["registry_id"] != registry_id:
                raise StateCorruptedError(
                    "%s: recovery anchor names a different registry "
                    "(%s)" % (self.dir, anchor["registry_id"]))
            if anchor["seq"] > jseq:
                raise StateLostError(
                    "ULID registry in %s reaches only journal seq "
                    "%d, but its recovery anchor proves issuance up "
                    "to seq %d; the state was rolled back and the "
                    "missing history cannot be reconstructed -- "
                    "UNAVAILABLE (F020-01)"
                    % (self.dir, jseq, anchor["seq"]))
            # F021-01: seq ordering alone is not enough -- the
            # journal's history must pass through the anchor's
            # exact (seq, tip) point. A same-seq journal with a
            # different tip is an alternate history, not this
            # registry's past. This check runs BEFORE any adoption
            # write below, so the anchor is never auto-advanced
            # from a journal that fails it.
            if _tip_at_seq(lines, anchor["seq"],
                           str(self.journal)) != anchor["tip"]:
                raise StateCorruptedError(
                    "%s: journal tip at the anchor's seq %d does "
                    "not match the recovery anchor; the live history "
                    "is not the history the anchor witnessed -- "
                    "refusing to adopt it or to move the anchor "
                    "(F021-01)"
                    % (self.dir, anchor["seq"]))
        if anchor is None:
            # F024-01, hardened by F025-01: an initialized state
            # (snapshot + journal present) whose recovery anchor
            # is GONE. The journal proves its own internal
            # consistency, never that it is the LATEST history --
            # recency is the anchor's whole role -- so the anchor
            # is never rebuilt from the journal here, and nothing
            # is written (no marker recreation either: marker
            # repair is permitted only with a matching anchor in
            # place). F024-01's single exception -- a crashed
            # FIRST initialization proven by an intent record --
            # is REMOVED (F025-01): her repro retro-fitted a
            # formally valid intent onto a rolled-back genesis
            # state and had the old history adopted as a fresh
            # initialization, and an intent's authenticity cannot
            # be proven inside this threat model. A crashed first
            # initialization now lands here too, indistinguishably
            # from a later anchor loss, and both require human
            # confirmation.
            raise StateLostError(
                "ULID registry in %s is initialized (journal "
                "seq %d) but its recovery anchor is missing; "
                "the local journal cannot prove it is the "
                "latest history, so the anchor is NOT rebuilt "
                "from it -- UNAVAILABLE. Recovery requires "
                "human confirmation (restore a verified "
                "backup into a NEW directory; see the module "
                "docstring) (F024-01/F025-01)"
                % (self.dir, jseq))
        # Crash recovery / adoption (idempotent): persist the
        # replayed state if the journal ran past the snapshot, and
        # bring the anchor up to the high-water mark.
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
            # matching anchor in place (the checks above) --
            # never for an anchorless initialized state, which
            # raised StateLostError before any write.
            self._write_marker(registry_id)
        if anchor is None or anchor["seq"] != jseq or \
                anchor["tip"] != tip:
            self._write_anchor(state)
        self._cache = (self._cache_key(), self._copy_state(state))
        return state

    def _initialize(self):
        """Locked first-init / adoption / loss detection.

        Runs entirely under the registry flock: parallel constructors
        serialize here instead of racing on a shared temp file.
        """
        lock_path = self.dir / LOCK_NAME
        with open(lock_path, "a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                state = self._load_locked()
                if state is None:
                    registry_id = secrets.token_hex(16)
                    # F025-01: no initialization-intent record is
                    # written (the F024 mechanism was removed --
                    # its authenticity was forgeable). A crash in
                    # the sequence below leaves an anchorless
                    # partial state that the next load refuses
                    # with StateLostError; completing or retiring
                    # it is a human decision, not an automatic
                    # recovery.
                    state = {"registry_id": registry_id, "seq": -1,
                             "tip": None, "issued": set(),
                             "tombstones": set()}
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
        """Run fn(state, emit) under the flock.

        emit(etype, **payload) appends a journal event and applies
        it to the in-memory state; the caller mutates the sets in
        step with the events it emits. Snapshot and anchor are
        rewritten only if at least one event was emitted.
        """
        lock_path = self.dir / LOCK_NAME
        with open(lock_path, "a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                state = self._load_locked()
                if state is None:
                    raise StateLostError(
                        "ULID registry in %s is not initialized"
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

    def _verified_state(self):
        """Journal-verified state for the READ APIs (F022-02).

        Takes the registry flock and runs the full _load_locked()
        verification (journal hash chain, snapshot<->journal
        prefix comparison, anchor identity + (seq, tip) point
        check). Read APIs must serve ONLY this state: a snapshot
        value the journal does not prove raises
        StateCorruptedError / StateLostError here instead of being
        returned to a caller as if it were true. Fail Closed.
        """
        lock_path = self.dir / LOCK_NAME
        with open(lock_path, "a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                state = self._load_locked()
                if state is None:
                    raise StateLostError(
                        "ULID registry in %s is not initialized"
                        % self.dir)
                return state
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
        registry_id, jseq, tip, issued, tombstones = \
            _replay_journal(lines, str(journal_path))
        if registry_id != snapshot["registry_id"] or \
                registry_id != meta["registry_id"] or \
                jseq != snapshot["journal_seq"] or \
                jseq != meta["generation"] or \
                tip != snapshot["journal_tip"] or \
                tip != meta["journal_tip"] or \
                issued != set(snapshot["issued"]) or \
                tombstones != set(snapshot["tombstones"]):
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
        included (gate finding F-RT2-01, stronger form)."""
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
        # F032: the witness binds the generation's BYTES, not
        # only its (registry, seq, tip): the digest of the
        # four components as read here must equal the digest
        # recorded at publication time. This is the check
        # that makes ANY at-rest divergence of the published
        # generation detectable on every load path --
        # including a created_at-only edit of the meta,
        # which no pre-F032 check could see at all (the
        # journal chain binds the journal, snapshot and
        # marker transitively, but created_at was bound by
        # nothing). A mismatch means the bytes on disk are
        # not the bytes the witness was written over --
        # Fail Closed, no auto-repair.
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
        bundle, findings F-RT2-01/F-RT2-02): the entry
        directory creation and the destination lock
        acquisition are inside the documented taxonomy
        (StateRestoreError on OS failure -- F-RT2-02), and
        the publication this call drives settles its claims
        only over bytes verified at the point of settling
        (see _publish_generation_locked, F032 paragraph).
        """
        backup_dir = Path(backup_dir)
        # F032 (gate finding F-RT2-02): the entry directory
        # creation is part of the backup path's taxonomy
        # coverage. _mkdir_persisted itself is shared with
        # the registry's own state paths and stays unwrapped
        # there; HERE, on the backup entry, an OS failure
        # (a parent component of the root is a regular file
        # was the gate's measured shape: raw FileExistsError)
        # is an environment refusal of the destination --
        # StateRestoreError, nothing written.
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
                    raise StateLostError("ULID registry in %s is not initialized" % self.dir)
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
                         "issued": sorted(state["issued"]),
                         "tombstones": sorted(state["tombstones"])},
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
        bundle, findings F-RT-1/F-RT-2): two contracts are
        completed here. (1) Publication claims ONLY what it
        validated: the staged re-read's parsed meta must
        equal the publisher's snapshotted meta field for
        field (format, kind, registry_id, generation,
        journal_tip, created_at); any divergence refuses
        the publish with StateCorruptedError BEFORE the
        witness update, and the witness is written from
        the VALIDATED staged meta, not from the caller's
        argument. The pre-F031 code discarded the
        validation result and wrote the witness from the
        argument, so staged bytes swapped between the
        staged writes and the re-read were published under
        claims they did not match. (2) No raw OSError
        escapes the backup load/publish paths: the load's
        scan stat and generation-directory open convert to
        StateCorruptedError (see _load_published_set), and
        the publication sequence's own OS failures -- the
        staging build, the witness write, the placement
        rename, the CURRENT write -- convert to
        StateRestoreError naming the state the root is
        left in. The path-based CURRENT write was the
        measured instance: with the root's PARENT swapped
        at the witness hook it raised a raw
        FileNotFoundError (the substance already failed
        closed on the next access; the exception type did
        not honour the taxonomy).

        F032 (pre-submission red-team gate on the F031
        bundle, findings F-RT2-01/F-RT2-02): the F031
        comparison guarded the staged re-read, but the
        claim is only SETTLED at the CURRENT flip, and the
        window validation -> witness -> rename -> CURRENT
        after the re-read was unguarded: a swap inside the
        staging directory at the witness hook, or inside
        the placed generation at the publish hook,
        published divergent bytes under a success return
        (silently for created_at; as an unrestorable
        current generation for a full alternate set or a
        registry_id swap). Two completions:
        (1) After the placement rename -- and after
        _publish_hook, the last seam before the flip --
        the PLACED generation is re-read through the
        safe-read path on the held root FD and compared
        byte-for-byte against the validated staged bytes;
        any divergence (or an unreadable placed
        generation) refuses with StateCorruptedError
        BEFORE the CURRENT write. CURRENT therefore flips
        only over bytes verified as the validated set at
        the point of settling: the publication-side form
        of the F022-03 invariant -- no byte that a claim
        (witness / CURRENT / success return) describes may
        change between its verification and the claim's
        completion. A refusal here leaves the root in the
        witness-ahead state, with the claimed generation
        present but FAILED in verification; the module
        docstring's recovery procedure covers exactly that
        state (the unverified generation is never flipped
        to; it is removed and the witness is rolled back
        by hand from the surviving CURRENT generation's
        verified values).
        (2) The witness now binds the generation's bytes:
        _write_high_water records components_sha256, the
        digest of the validated staged components, and
        _load_published_set verifies it on every load --
        so an at-rest divergence of a published
        generation, created_at included, is detectable on
        the load paths too, not only inside the
        publication window (witness format
        issuance-backup-high-water/2; /1 records are
        refused, not migrated).
        Taxonomy coverage, stated exactly (F-RT2-02
        completed the F031 claim, which had not reached
        the directory-creation seam): on the CREATE path
        -- entry directory creation (create_backup and
        this method) and destination lock acquisition
        convert to StateRestoreError; the load converts to
        StateCorruptedError; the publication sequence
        (staging build, witness write, placement rename,
        CURRENT write) converts to StateRestoreError; the
        placed-generation verification converts to
        StateCorruptedError. On the RESTORE path -- the
        backup-root parent creation, the destination lock
        acquisition and the target directory creation
        convert to StateRestoreError, and the single load
        to StateCorruptedError. _mkdir_persisted itself is
        NOT wrapped: it is shared with the registry's own
        state paths (state directory, anchor parent),
        whose callers keep their pre-existing behavior;
        the wrapping is at the backup entry call sites
        only, per case. No broader claim is made: the
        restore COMMIT phase keeps its own contract
        (staged commit with rollback to the exact
        pre-restore bytes; a failure there propagates
        after the rollback), and the registry's own state
        paths are not backup paths.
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
            # F032 (gate finding F-RT2-01): the point of
            # settling is the CURRENT flip, so the bytes the
            # claim is about to describe are verified THERE,
            # not only at the staged re-read. The placed
            # generation is re-read through the safe-read
            # path on the held root FD and compared
            # BYTE-FOR-BYTE against the validated staged
            # bytes (all four components, meta included).
            # This runs after _publish_hook -- the last test
            # seam before the CURRENT write -- so a swap in
            # EITHER post-validation window (the staging
            # directory at the witness hook, the placed
            # generation at the publish hook) is caught
            # here: a created_at-only swap, a registry_id
            # swap, and a full internally-consistent
            # alternate-set swap all diverge from the
            # validated bytes, whatever their own internal
            # consistency. On any divergence -- or if the
            # placed generation cannot even be read -- the
            # publish refuses with StateCorruptedError
            # BEFORE the CURRENT write: CURRENT keeps
            # naming the previous generation, and the root
            # is in the documented witness-ahead state (the
            # witness claims a generation whose placed bytes
            # FAILED verification; the human procedure in
            # the module docstring resolves it -- the
            # unverified generation is never flipped to).
            # This is the publication-side form of the
            # F022-03 invariant: no byte a claim describes
            # may change between its verification and the
            # claim's completion.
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
                    "the module docstring) (F032)"
                    % (backup_dir, gen_name, exc))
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
                    "per the module docstring) (F032)"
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
        """Restore a registry directory from a backup (F020-01).

        Refusals (StateRestoreError): the target still has a live
        state file (restore never overwrites existing state); the
        target anchor names a different registry; the backup's
        generation is older than the target anchor's high-water
        mark; or the backup's history does not pass through the
        anchor's exact (seq, tip) point (F021-01/F021-03). An
        invalid backup raises StateCorruptedError before anything
        is written.

        F021-02 (TOCTOU): NO restore permission is decided by
        pre-lock checks. The backup itself is validated read-only
        first, but every fact about the TARGET -- state-file
        presence, marker content, live journal state, anchor
        registry_id / seq / tip versus the backup history -- is
        re-verified AFTER the target directory lock is acquired,
        and only then is anything written. _pre_lock_hook is a
        test-only seam invoked in the window between backup
        validation and lock acquisition, so a test can inject a
        competing initialization exactly where the race lived.

        F022-03: the backup is read ONCE into memory and validated
        as bytes; the restore writes THOSE bytes (never a second
        read of the backup). The commit is staged and atomic on
        failure: the verified journal/snapshot/marker bytes are
        written to a staging directory inside the target directory
        and fsynced, then renamed into place; if anything fails
        during the commit, the target files and the anchor are
        rolled back to their exact pre-restore bytes (or removed
        if they did not exist), so a failed restore leaves no
        half-written state set behind.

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

        F026-01: resolution enforces the full verification
        contract of _verify_current_witness, including rule
        (i): a final-named generation beyond the witness --
        e.g. generation-000002 left in place while CURRENT and
        the witness were both rolled back to generation 1 --
        refuses the restore even into a fresh destination.
        Staging-named residue found in or next to the root
        is reported on the returned instance as
        backup_residue (rule (iii); F028-01 moved staging
        inside the root, and _backup_residue_names reports
        both the root-internal form and the legacy sibling
        form); it is never deleted automatically.

        F030-01: the read above is the F030-01 single load
        (_load_published_set): CURRENT, the witness and the
        generation's components are read exactly once, the
        same bytes are verified against the witness, and
        the commit writes those bytes. The pre-F030 double
        read (verify in _verify_current_witness, then
        re-read for the restore) is gone, so a substitution
        between verification and use has no window.

        F032 (pre-submission red-team gate on the F031
        bundle, finding F-RT2-02): the restore entry seams
        are inside the taxonomy -- the backup-root parent
        creation, the destination lock acquisition and the
        target directory creation convert OS failures to
        StateRestoreError (the gate's measured shape: a
        regular file as a parent component of the restore
        target leaked a raw NotADirectoryError). The single
        load additionally verifies the components digest
        the witness bound at publication (F-RT2-01), so a
        published generation whose bytes diverged at rest
        -- a created_at-only meta edit included -- is
        refused here as StateCorruptedError.
        """
        directory = Path(directory)
        backup_dir = Path(backup_dir)
        if anchor_path is None:
            name = directory.name or "registry"
            anchor_path = directory.parent / (name + ".ulid-anchor.json")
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
        # brand new -- freshness is a property of the backup,
        # not of the target.
        # F032 (gate finding F-RT2-02): the restore entry's
        # directory creation and lock acquisition are inside
        # the taxonomy, per case -- a parent component of
        # the backup root (or, below, of the restore target)
        # being a regular file is an environment refusal,
        # StateRestoreError, never a raw OSError.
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
                    live_id, live_seq, live_tip, _, _ = \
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
                            "%d; restoring it would roll issuance "
                            "back (F020-01)"
                            % (meta["generation"], anchor["seq"]))
                    # F021-01/F021-03: the backup's history must
                    # pass through the anchor's exact (seq, tip)
                    # point -- a same-seq backup with a different
                    # tip is an alternate history and is refused.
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
                     "issued": set(snapshot["issued"]),
                     "tombstones": set(snapshot["tombstones"])}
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

    def contains(self, ulid):
        """Membership against JOURNAL-VERIFIED state (F022-02).

        Previously this read the snapshot directly, so a ULID
        forged into the snapshot's issued set -- journal untouched
        -- was served as True. Now the answer comes from
        _verified_state(): the flock is held and the snapshot must
        match its journal prefix and the anchor's witnessed
        history, or the read fails closed with
        StateCorruptedError / StateLostError and NO value is
        returned. Tombstoned IDs count as contained (they are
        known to the registry and must never be reissued).
        """
        state = self._verified_state()
        return ulid in state["issued"] or \
            ulid in state["tombstones"]

    def register(self, ulid):
        """Register an externally produced ID. False on collision.

        F021-04: the value is format-validated BEFORE any journal
        append (and before the lock is even taken); a malformed
        value raises ValueError and leaves the journal
        byte-identical. Previously an invalid value was journaled
        and the registry then failed its own replay on restart --
        the API was corrupting its own journal.
        """
        if not _looks_like_ulid(ulid):
            raise ValueError(
                "register() requires a 26-character Crockford-"
                "base32 ULID string; rejected before any journal "
                "append (F021-04): %r" % (ulid,))

        def _do(state, emit):
            if ulid in state["issued"] or ulid in state["tombstones"]:
                return False
            emit("issue", ulid=ulid)
            state["issued"].add(ulid)
            return True
        return self._locked(_do)

    def mark_deleted(self, ulid):
        """Move an issued ID to the tombstone set (never reusable).

        F021-04: same input contract as register() -- a malformed
        value raises ValueError before any journal append.
        """
        if not _looks_like_ulid(ulid):
            raise ValueError(
                "mark_deleted() requires a 26-character Crockford-"
                "base32 ULID string; rejected before any journal "
                "append (F021-04): %r" % (ulid,))

        def _do(state, emit):
            if ulid in state["issued"]:
                emit("delete", ulid=ulid)
                state["issued"].discard(ulid)
                state["tombstones"].add(ulid)
                return True
            return ulid in state["tombstones"]
        return self._locked(_do)

    def history(self):
        """The verified issuance history: (seq, type, ulid) tuples
        replayed from the journal. Evidence/diagnostic use.

        F022-02: the journal is read and replayed INSIDE the
        registry lock (via the verified load), so a concurrent
        append cannot tear the read between verification and use.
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
                               event.get("ulid")))
            return events
        return self._locked(_do)


class MonotonicULIDIssuer:
    """Strictly monotonic ULID generator bound to a registry.

    Monotonicity is per issuer instance/process (the D3 condition is
    'within one issuing body'); library-wide uniqueness across
    issuers is enforced by the registry check before registration.
    """

    def __init__(self, registry, clock_ms=None):
        self.registry = registry
        self._clock_ms = clock_ms or (lambda: int(time.time() * 1000))
        self._last_ts = -1
        self._last_random = -1
        self._issue_lock = threading.Lock()

    def _next_candidate(self):
        ts = self._clock_ms()
        if ts > self._last_ts:
            random_value = secrets.randbits(RANDOM_BITS)
        else:
            # Same millisecond (or a backwards clock): keep the last
            # timestamp and increment the random component -- the
            # monotonic ULID construction. Never re-draw.
            ts = self._last_ts
            random_value = self._last_random + 1
            if random_value >= (1 << RANDOM_BITS):
                # Astronomically unreachable; fail loudly, never wrap.
                raise RuntimeError("ULID random component exhausted")
        self._last_ts = ts
        self._last_random = random_value
        return encode_ulid(ts, random_value)

    def issue(self):
        """Issue and register a fresh ULID. Collision -> retry with
        the next monotonic candidate; tombstoned values are skipped
        the same way, so a deleted ID can never come back.

        F019-04C: the whole generate-and-register sequence holds the
        instance lock, so concurrent callers on this issuer receive
        their values in strictly increasing order.
        """
        with self._issue_lock:
            while True:
                candidate = self._next_candidate()
                if self.registry.register(candidate):
                    return candidate
