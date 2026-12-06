"""Phase 2 lab implementation: B-type STORED ingestion.

Implements the frozen write order of supplement_crawler_v2_r008-07
section 5.2 (steps 1-8) and the durability contract of section
5.2.1 (R017-03), against SYNTHETIC data in the lab only:

  1. read the source body
  2. compute the pre-storage SHA-256
  3. write a temp file inside the storage layer's staging area
     (never directly at the final location); fsync the temp file
  4. re-read the temp file and recompute the SHA-256
  5. compare; on mismatch record the failure, discard the temp
     file, and reflect NOTHING in manifest or catalog
  6. place the final version by atomic rename within the same
     filesystem (staging and storage must share st_dev, checked
     before ingestion starts); never overwrite an existing
     version -- a new version is a new file
  7. update the manifest (temp file + fsync of the temp file's
     CONTENT before rename + atomic rename + directory fsync)
  8. update the catalog LAST; only now does the record become
     ACTIVE

Invariants (5.2): the catalog never points ACTIVE at a record
whose storage/manifest side is incomplete. At the start of every
run a THREE-WAY cross-check (storage layer / manifest / catalog)
runs; any record_id whose three views disagree is reported as
"ingest incomplete (re-run required)" and is NOT treated as
ACTIVE or as freshness-verified.

Re-running ingest for a record whose cross-check shows an
incomplete state completes the missing steps idempotently: an
already-placed stored version whose hash matches the source is
reused (never duplicated), and manifest/catalog entries are
written exactly once per (record_id, revision).

fsync discipline (phase2_test_plan_r017 section 1.1):
  file contents : (a) stored temp file, (b) manifest temp file
                  (and, by the same discipline, the catalog temp
                  file)
  directories   : staging dir (temp entry creation), storage dir
                  (final entry appearance via rename), the
                  manifest/catalog placement dir (root)
Every fsync is reported to an optional observer callback as
(kind, path) with kind in {"file", "dir"} so tests can verify
the correspondence table mechanically (P2-R3-04).

Crash injection: ingest() accepts _crash_hook(boundary_name),
invoked AFTER each numbered step completes, with boundary names
"after_step1" .. "after_step8". Tests run ingestion in a child
process whose hook calls os._exit() at the chosen boundary --
an in-process exception cannot model a crash (cleanup would
run), the same convention as the Phase 1 crash tests.

F057-03 (design-review, TOP priority): the source read
of step 1 goes through the APPROVED components, never a direct
read: allowed-root path validation (path_validation) binds the
source's (st_dev, st_ino) identity, then Phase 1's capped
consistent read (read_consistent, per-file cap 64 MiB) reads
the body under that identity, and step 3 stores THOSE SAME
bytes (the read result's data, whose sha256 is the step-2
pre-storage hash). A refused read (over-limit, unstable,
unavailable) raises IngestError: the body is never stored and
the record never becomes ACTIVE. The step-4 re-read of the
temp file and the cross-check's stored-file hashes likewise
go through read_hash(). The remaining direct reads in this
module are of the store's OWN bookkeeping files (manifest /
catalog JSON written by _atomic_json_update below) -- they
are not ingestion sources or stored bodies.

F057-06 (design-review): revision numbers come ONLY
from the formal D4 issuer (StoredRevisionIssuer). This module
never computes a revision from the manifest (the pre-F057
code took max(existing)+1, a second numbering authority that
agreed with the trial driver's separately issued revision
only because every ingestion was a first ingestion). The
issuer is bound at construction (the trial driver passes its
own instance) or created lazily with its state inside the
store root. Issuance happens at the moment a NEW placement is
decided -- after the already-ingested / placed / orphan
checks -- so a crash before placement burns no number, a
crash after placement is resumed by adopting the placed
version's already-issued number, and a crash between issuance
and placement leaves a gap, which D4 explicitly allows.

Gate fix (red-team gate on the F057 round, F-RT-5): the
adoption paths above were only half of the contract. The
resume path took the revision from the FILE NAME (orphan
adoption) or the MANIFEST's claim (placed entry) without
asking the issuer, so a planted orphan file rec__r7.bin with
a matching body -- or a forged manifest entry at revision 7
with its file planted -- was adopted as revision 7 while the
issuer's journal had never issued it, and the next genuine
version then took the issuer's 1, leaving the manifest
sequence [7, 1]. Now EVERY adoption is validated against the
issuer's journal (history()): a manifest entry or orphan file
naming a revision the journal does not prove was issued for
that record is an inconsistency and the ingest FAILS CLOSED
(IngestError) -- the claimed number is never adopted, and no
new number is silently substituted for it. Legitimate crash
recovery is unaffected: issuance precedes placement, so a
genuinely placed version's number is always in the journal.

Gate fix (F-RT-6, class D/I -- INV-2 on the claim side): the
placed-entry path rewrote the catalog ACTIVE and returned
success ("resumed") on the manifest's claim alone, without
verifying the stored file exists: delete the stored file and
re-ingest returned success while cross_check() reported the
record incomplete. Now a success / ACTIVE claim is made only
over bytes verified to exist in THIS operation: the placed
entry's stored file is re-hashed through read_hash() and must
equal the manifest's sha256_at_storage. If the file is
MISSING, the verified source bytes are re-placed under the
SAME already-issued revision (steps 3-6; no new issuance)
before steps 7-8 run. If the file is present but unreadable
or its hash differs, the ingest FAILS CLOSED -- a placed
version is never overwritten and a claim is never made over
unverified bytes.

Gate fix round 2 (F-RT-7, class D/I): the F-RT-5/F-RT-6
fixes validated adoption against the issuer's journal and
the stored bytes, but not against the MANIFEST's own
existing claims. Orphan adoption (gate repro V-d2):
revision 1 issued + placed + manifested for body X; the
stored file replaced by a same-named file holding body Y;
ingesting Y was adopted as "resumed" revision 1 -- the
manifest gained a SECOND revision-1 entry (hash Y) and
the catalog's sha256 was rewritten to Y, so the bytes an
issued revision names changed under the same revision
number. Now every path that creates or adopts a manifest
entry for a revision first checks the manifest does not
already name that (record_id, revision): orphan adoption
refuses when ANY entry for the revision exists (a
matching-hash entry would have been adopted as the
placed version, so a surviving entry necessarily names a
different body); placed-entry adoption and the
idempotent fast path require the candidate to be the
UNIQUE entry for its revision; fresh placement refuses
when the freshly issued revision is already manifested
(forged entry at the next number, journal-rollback
shape). All refusals are IngestError -- Fail Closed; no
duplicate is appended and the catalog hash of an
existing revision is never rewritten. Defense in depth
on the verification side: cross_check() reports
duplicate (record_id, revision) manifest entries as a
problem in itself (it previously dictionary-ized entries
by revision, so a later duplicate silently hid the
earlier one and the corrupted store still read ACTIVE).

Gate fix round 3 (F-RT-8, class D/I -- minting by burn):
the F-RT-7 fresh-placement guard ran AFTER the issuer
consumed the number. With a forged manifest entry at the
issuer's next number (gate repro W-e), a genuine ingest
issued that number, was then refused by the guard, and
the burned journal record -- bound to (record, number)
only, never to a body -- afterwards satisfied the F-RT-5
adoption check for the FORGED body: re-presenting it
succeeded (resumed), and the catalog rolled back from
the genuine latest revision to the forged one. The same
laundering shape arises from a crash gap (issued, never
placed). Two halves close it:
  (1) The collision check now runs BEFORE consumption:
      the issuer's next number is peeked (last_issued+1,
      journal-verified) and a manifest entry already
      naming it refuses the ingest with the journal left
      byte-unchanged -- a refused ingest mints no journal
      state. The post-issuance guard remains as a second
      layer.
  (2) Issuance is bound to the body: fresh placement
      issues with body_sha256 = the verified source hash,
      and every adoption validation (idempotent fast
      path, placed entry, orphan) requires the journal's
      recorded binding for that revision to EQUAL the
      claimed hash -- not merely that the number was
      issued. A number issued for body X can never adopt
      body F, burned or crash-gapped alike. A legacy
      UNBOUND issuance (the trial store's three records
      were issued before bindings existed) proves the
      number only: adoption over it Fails Closed, with no
      implicit migration or retro-binding.
"""
import hashlib
import json
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent
                       / "phase1"))
from path_validation import (  # noqa: E402
    PathRefusedError, validate_allowed_path)
from read_consistency import read_consistent, read_hash  # noqa: E402
from revision_issuance import StoredRevisionIssuer  # noqa: E402


class IngestError(RuntimeError):
    """Ingestion failed; the record was not reflected anywhere."""


class IngestConfigError(RuntimeError):
    """The storage layout violates the contract (e.g. staging and
    storage on different filesystems). Refused before starting."""


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


def _now():
    return datetime.now().astimezone().isoformat()


def _fsync_file(path, observer=None):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    if observer is not None:
        observer("file", str(path))


def _fsync_dir(path, observer=None):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    if observer is not None:
        observer("dir", str(path))


def _atomic_json_update(path, payload, observer=None):
    """temp file -> fsync temp CONTENT -> rename -> fsync dir.

    Used for both the manifest (step 7) and the catalog (step 8);
    phase2_test_plan_r017 1.1 item 2 requires the manifest temp
    file itself to be fsynced BEFORE its rename.
    """
    path = Path(path)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent),
                                    prefix=path.name + ".tmp-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(json.dumps(payload, ensure_ascii=False,
                               indent=1).encode("utf-8"))
            f.flush()
            os.fsync(f.fileno())
        if observer is not None:
            observer("file", tmp_name)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    _fsync_dir(path.parent, observer)


def _read_json(path, default):
    path = Path(path)
    if not path.exists():
        return default
    return json.loads(path.read_bytes().decode("utf-8"))


class StoredIngestor:
    """One storage layer: root/{staging,storage,manifest.json,
    catalog.json}. All synthetic lab data.

    revision_issuer: the formal D4 StoredRevisionIssuer that
    alone decides revision numbers (F057-06). May be passed in
    (the trial driver shares its instance); when omitted, one
    is created lazily with state under the store root.
    allowed_source_roots: when given, every ingested source
    must validate inside one of these roots and the read is
    bound to the validated identity (F057-03 / R017-04). When
    omitted (synthetic lab callers with ad-hoc temp sources),
    the capped consistent read still applies; only the
    allowed-root binding is skipped."""

    def __init__(self, root, revision_issuer=None,
                 allowed_source_roots=None):
        self._revision_issuer = revision_issuer
        self.allowed_source_roots = allowed_source_roots
        self.root = Path(root)
        self.staging = self.root / "staging"
        self.storage = self.root / "storage"
        self.manifest_path = self.root / "manifest.json"
        self.catalog_path = self.root / "catalog.json"
        self.staging.mkdir(parents=True, exist_ok=True)
        self.storage.mkdir(parents=True, exist_ok=True)
        # 5.2.1 item 2: staging -> final placement must be an
        # atomic rename within ONE filesystem. A layout that
        # splits them across filesystems is refused up front.
        if os.stat(self.staging).st_dev != os.stat(self.storage).st_dev:
            raise IngestConfigError(
                "staging and storage are on different filesystems "
                "(st_dev %d != %d); atomic rename placement is "
                "impossible" % (os.stat(self.staging).st_dev,
                                 os.stat(self.storage).st_dev))

    # -------------------------------------------------- views --

    def _manifest(self):
        return _read_json(self.manifest_path, {"records": {}})

    def _catalog(self):
        return _read_json(self.catalog_path, {"records": {}})

    @property
    def revision_issuer(self):
        """The one D4 issuance authority for this store
        (F057-06), created lazily on first use when the
        caller did not bind one."""
        if self._revision_issuer is None:
            self._revision_issuer = StoredRevisionIssuer(
                self.root / "revision_state",
                anchor_path=self.root / "revision_anchor.json")
        return self._revision_issuer

    def _issued_revisions(self, record_id):
        """The revision values the formal issuer's JOURNAL
        proves it issued for record_id (F-RT-5).

        Read from the verified journal replay (history()) --
        never from the snapshot, and never from the store's
        own claims (file names, manifest entries). Adoption of
        a placed version is legitimate only for a revision in
        this set: issuance precedes placement in the write
        order, so every genuinely placed version's number is
        here, and every number NOT here was never the
        issuer's to give."""
        return {value for (_seq, etype, rid, value)
                in self.revision_issuer.history()
                if etype == "issue" and rid == record_id
                and isinstance(value, int)}

    def _issue_bindings(self, record_id):
        """{revision: body_sha256 or None} -- the bodies the
        issuer's journal binds this record's revisions to
        (F-RT-8), from the issuer's journal-verified replay
        (issue_bindings()). A revision mapped to None was
        issued UNBOUND (legacy): the number is proven, the
        body is not. A revision absent from the dict was
        never issued."""
        return self.revision_issuer.issue_bindings(record_id)

    @staticmethod
    def _require_binding(bindings, record_id, revision,
                         claimed_sha256, claim):
        """Fail Closed unless the journal binds revision to
        EXACTLY claimed_sha256 (F-RT-8).

        Number-existence (F-RT-5) is necessary but no longer
        sufficient: a burned or crash-gapped issuance proves
        the number was consumed, not that it was consumed
        FOR the body now claiming it. An unbound legacy
        issuance binds nothing, so it satisfies no claim.
        """
        bound = bindings.get(revision)
        if bound is None:
            raise IngestError(
                "%s claims revision %d for %s, but the "
                "revision issuer's journal carries no body "
                "binding for that issuance (unbound legacy "
                "issuance, or never issued); an unbound "
                "issuance proves the number, not the body -- "
                "refusing to adopt (F-RT-8)"
                % (claim, revision, record_id))
        if bound != claimed_sha256:
            raise IngestError(
                "%s claims revision %d for %s with body "
                "sha256 %s, but the revision issuer's "
                "journal binds that revision to body sha256 "
                "%s; a number issued for one body can never "
                "adopt another -- refusing (F-RT-8)"
                % (claim, revision, record_id,
                   claimed_sha256, bound))

    @staticmethod
    def _revision_entry_count(entries, revision):
        """How many of a record's manifest entries name
        revision (F-RT-7). A revision names exactly one
        body, so every path that creates or adopts a
        manifest entry for a revision checks this first:
        adoption requires the manifest to not already name
        the revision (orphan / fresh placement) or to name
        it exactly once, by the candidate itself (placed
        entry / idempotent fast path)."""
        return sum(1 for e in entries
                   if e["revision"] == revision)

    def _stored_files(self):
        # Stored bodies are hashed through the capped
        # hash-only path (F057-03), never a direct read. A
        # stored file that cannot be read consistently maps
        # to None, which the cross-check reports as a hash
        # mismatch (Fail Closed), never as a match.
        out = {}
        for p in sorted(self.storage.iterdir()):
            if p.is_file():
                result = read_hash(p)
                out[p.name] = (result.sha256
                               if result.status == "OK" else None)
        return out

    # ------------------------------------------- cross-check --

    def cross_check(self):
        """Three-way cross-check (storage / manifest / catalog).

        Returns {"incomplete": [record_id, ...], "details":
        {record_id: [problem, ...]}, "active": [record_id, ...]}.
        A record is ACTIVE-consistent only when the catalog says
        ACTIVE, the manifest holds the catalog's current
        revision, and the stored file for that revision exists
        with the manifest's sha256_at_storage.

        Duplicate manifest entries for one (record_id,
        revision) are reported as a problem in themselves
        (F-RT-7): a revision names exactly one body, so a
        manifest holding two entries for it is inconsistent
        even when each entry would pass the per-entry checks
        under a dict overwrite (which silently hides the
        earlier entry behind the later one).
        """
        manifest = self._manifest()["records"]
        catalog = self._catalog()["records"]
        stored = self._stored_files()
        ids = set(manifest) | set(catalog)
        # Stored files whose record_id has neither manifest nor
        # catalog entry are orphans of a crash between steps 6
        # and 7: attribute them to their record_id.
        for name in stored:
            rid = name.rsplit("__r", 1)[0]
            ids.add(rid)
        incomplete, active = [], {}
        details = {}
        for rid in sorted(ids):
            problems = []
            entries = manifest.get(rid, [])
            by_rev = {}
            rev_counts = {}
            for e in entries:
                by_rev[e["revision"]] = e
                rev_counts[e["revision"]] = \
                    rev_counts.get(e["revision"], 0) + 1
            for rev in sorted(rev_counts):
                if rev_counts[rev] > 1:
                    problems.append(
                        "manifest holds %d entries for "
                        "revision %d (duplicate revision "
                        "entries; a revision names exactly "
                        "one body)" % (rev_counts[rev], rev))
            cat = catalog.get(rid)
            names_for_rid = {n: h for n, h in stored.items()
                             if n.rsplit("__r", 1)[0] == rid}
            for rev, e in by_rev.items():
                if e["stored_name"] not in stored:
                    problems.append(
                        "manifest revision %d names missing "
                        "stored file %s" % (rev, e["stored_name"]))
                elif stored[e["stored_name"]] != e["sha256_at_storage"]:
                    problems.append(
                        "stored file %s hash differs from "
                        "manifest sha256_at_storage (revision %d)"
                        % (e["stored_name"], rev))
            for name in names_for_rid:
                rev = int(name.rsplit("__r", 1)[1].split(".")[0])
                if rev not in by_rev:
                    problems.append(
                        "stored file %s has no manifest entry "
                        "(crash between steps 6 and 7, or orphan)"
                        % name)
            if cat is not None:
                if cat.get("state") != "ACTIVE":
                    problems.append("catalog state is %r, not "
                                    "ACTIVE" % (cat.get("state"),))
                else:
                    rev = cat.get("current_revision")
                    e = by_rev.get(rev)
                    if e is None:
                        problems.append(
                            "catalog ACTIVE at revision %r with "
                            "no manifest entry" % (rev,))
                    elif e["stored_name"] not in stored:
                        problems.append(
                            "catalog ACTIVE but stored file %s "
                            "is missing" % e["stored_name"])
                    elif cat.get("sha256") != e["sha256_at_storage"]:
                        problems.append(
                            "catalog sha256 differs from manifest "
                            "sha256_at_storage")
            elif entries:
                problems.append(
                    "manifest has entries but the catalog has no "
                    "record (crash between steps 7 and 8)")
            if problems:
                incomplete.append(rid)
                details[rid] = problems
            elif cat is not None:
                active[rid] = cat
        return {"incomplete": incomplete, "details": details,
                "active": sorted(active)}

    def is_active(self, record_id):
        """A record counts as ACTIVE only if the three-way
        cross-check finds it fully consistent -- never from the
        catalog alone (5.2.1 item 4)."""
        return record_id in self.cross_check()["active"]

    # ------------------------------------------------ ingest --

    def ingest(self, record_id, source_path, provenance,
               _crash_hook=None, _fsync_observer=None):
        """Run steps 1-8 for one record. Returns a result dict:
        {"status": "ingested"|"already_ingested"|"resumed",
         "revision": int, "sha256": str}."""
        hook = _crash_hook or (lambda name: None)
        obs = _fsync_observer
        source_path = Path(source_path)

        check = self.cross_check()
        manifest = self._manifest()
        entries = manifest["records"].get(record_id, [])

        # Step 1-2 (F057-03): validate the source path against
        # the allowed roots, then read it through the capped
        # consistent read bound to the validated identity; the
        # pre-storage hash is that read's hash, and step 3
        # stores THAT read's bytes -- one read, one body. A
        # refused read fails the ingest before anything is
        # reflected anywhere.
        identity = None
        if self.allowed_source_roots is not None:
            try:
                validation = validate_allowed_path(
                    source_path, self.allowed_source_roots)
            except PathRefusedError as exc:
                raise IngestError(
                    "source path refused for %s: %s"
                    % (record_id, exc))
            identity = validation["identity"]
        read = read_consistent(source_path,
                               expected_identity=identity)
        if read.status != "OK":
            raise IngestError(
                "source read for %s refused: %s (%s); nothing "
                "stored, record not ACTIVE"
                % (record_id, read.status, read.detail))
        data = read.data
        hook("after_step1")
        pre_hash = read.sha256
        hook("after_step2")

        # The issuer's journal is the ONLY authority on which
        # revisions exist for this record (F-RT-5); every
        # adoption below is validated against it. F-RT-8:
        # the journal's body BINDINGS are the authority on
        # which body each revision was issued for; adoption
        # requires the binding to match the claimed hash.
        issued = self._issued_revisions(record_id)
        bindings = self._issue_bindings(record_id)

        # Idempotent fast path: already fully ingested with
        # the same body -> nothing to do, no duplicate
        # version. The matching entry's revision must ALSO be
        # journal-proven (F-RT-5): a fully forged but
        # self-consistent manifest/file/catalog triple at an
        # un-issued revision is not "already ingested" -- it
        # falls through to the adoption checks below, which
        # refuse it. The matching entry must also be the
        # UNIQUE entry for its revision (F-RT-7): a
        # duplicated revision is an inconsistency, never an
        # idempotent hit (cross_check already reports the
        # record incomplete in that state; this guard keeps
        # the fast path itself from blessing it). And the
        # journal must bind the revision to THIS body
        # (F-RT-8): an entry at a revision issued for a
        # different body -- or at an unbound legacy revision
        # -- is not "already ingested" either; it falls
        # through to the placed-entry check, which refuses
        # it by name.
        if record_id not in check["incomplete"]:
            for e in entries:
                if e["sha256_at_storage"] == pre_hash and \
                        e["revision"] in issued and \
                        bindings.get(e["revision"]) == \
                        e["sha256_at_storage"] and \
                        self._revision_entry_count(
                            entries, e["revision"]) == 1 and \
                        self.is_active(record_id) and \
                        self._catalog()["records"][record_id][
                            "current_revision"] == e["revision"]:
                    read.release()
                    return {"status": "already_ingested",
                            "revision": e["revision"],
                            "sha256": pre_hash}

        # Resume support: a stored version with this exact
        # hash may already be placed (crash after step 6).
        # Reuse it; never place a duplicate (P2-R3-03).
        placed = None
        for e in entries:
            if e["sha256_at_storage"] == pre_hash:
                placed = e
                break
        stored_map = None
        replace = False
        if placed is not None:
            # F-RT-5: a manifest claim is adoptable only if
            # the issuer's journal proves it issued this
            # revision for this record. An un-issued claim is
            # an inconsistency: Fail Closed, never adopt the
            # claimed number, never silently substitute one.
            if placed["revision"] not in issued:
                read.release()
                raise IngestError(
                    "manifest entry for %s claims revision %d, "
                    "which the revision issuer's journal does "
                    "not record as issued for this record; "
                    "refusing to adopt an un-issued revision "
                    "(F-RT-5)" % (record_id, placed["revision"]))
            # F-RT-8: the journal must bind this revision to
            # the entry's body. A burned issuance (genuine
            # ingest refused after consuming the number) or
            # a crash gap leaves the number journal-proven
            # but bound to a DIFFERENT body (or, legacy, to
            # none); neither can adopt this entry.
            try:
                self._require_binding(
                    bindings, record_id, placed["revision"],
                    placed["sha256_at_storage"],
                    "manifest entry")
            except IngestError:
                read.release()
                raise
            # F-RT-7: the candidate must be the UNIQUE
            # manifest entry for its revision. A second
            # entry naming the same revision means the
            # revision's body is already ambiguous -- which
            # of the duplicates a success claim would bless
            # is arbitrary, so adoption Fails Closed.
            dup_count = self._revision_entry_count(
                entries, placed["revision"])
            if dup_count > 1:
                read.release()
                raise IngestError(
                    "manifest holds %d entries for %s "
                    "revision %d; duplicate revision entries "
                    "are an inconsistency -- refusing to "
                    "adopt any of them (F-RT-7)"
                    % (dup_count, record_id,
                       placed["revision"]))
            # F-RT-6: the success claim below may only be
            # made over bytes verified to exist in THIS
            # operation. Re-hash the claimed stored file
            # through the capped hash-only path and compare
            # against the manifest's sha256_at_storage.
            stored_map = self._stored_files()
            if placed["stored_name"] not in stored_map:
                # The stored file is MISSING: the claim's
                # bytes are not there. Re-place the verified
                # source bytes under the SAME already-issued
                # revision (steps 3-6 in the placement block
                # below; no new issuance) -- never return
                # success over absent bytes.
                replace = True
            elif stored_map[placed["stored_name"]] is None:
                read.release()
                raise IngestError(
                    "stored file %s for %s revision %d is "
                    "present but could not be read "
                    "consistently; refusing to claim ACTIVE "
                    "over unverified bytes (F-RT-6)"
                    % (placed["stored_name"], record_id,
                       placed["revision"]))
            elif stored_map[placed["stored_name"]] != \
                    placed["sha256_at_storage"]:
                read.release()
                raise IngestError(
                    "stored file %s hash differs from the "
                    "manifest's sha256_at_storage for %s "
                    "revision %d; inconsistency -- refusing "
                    "to adopt or overwrite a placed version "
                    "(F-RT-6)" % (placed["stored_name"],
                                  record_id,
                                  placed["revision"]))
        orphan_name = None
        if placed is None:
            if stored_map is None:
                stored_map = self._stored_files()
            for name in sorted(stored_map):
                if name.rsplit("__r", 1)[0] != record_id:
                    continue
                if stored_map[name] == pre_hash:
                    orphan_name = name
                    break
            if orphan_name is not None:
                # F-RT-5: the file NAME is a claim, not an
                # authority. A genuinely placed orphan's
                # number was issued before placement and is
                # in the journal; a planted file's is not.
                orphan_revision = int(
                    orphan_name.rsplit("__r", 1)[1]
                    .split(".")[0])
                if orphan_revision not in issued:
                    read.release()
                    raise IngestError(
                        "stored file %s claims revision %d, "
                        "which the revision issuer's journal "
                        "does not record as issued for %s; "
                        "refusing to adopt an un-issued "
                        "revision (F-RT-5)"
                        % (orphan_name, orphan_revision,
                           record_id))
                # F-RT-8: the journal must bind the orphan's
                # revision to the orphan's body (which the
                # stored-file scan above matched to the
                # source's verified hash). A file planted
                # under a burned or crash-gapped number
                # names a body the number was not issued
                # for; an unbound legacy number binds no
                # body at all. Both Fail Closed here.
                try:
                    self._require_binding(
                        bindings, record_id, orphan_revision,
                        pre_hash, "stored file %s" % orphan_name)
                except IngestError:
                    read.release()
                    raise
                # F-RT-7: the manifest must not already
                # name this revision. A matching-hash entry
                # would have been adopted as the placed
                # version above, so any entry still present
                # for this revision names a DIFFERENT body:
                # adopting the orphan would append a second
                # entry for the revision and rewrite which
                # body the issued revision names. Fail
                # Closed -- no duplicate entry, no catalog
                # rewrite.
                if self._revision_entry_count(
                        entries, orphan_revision) > 0:
                    read.release()
                    raise IngestError(
                        "manifest already holds an entry "
                        "for %s revision %d naming a "
                        "different body; refusing to adopt "
                        "stored file %s under an "
                        "already-named revision (F-RT-7)"
                        % (record_id, orphan_revision,
                           orphan_name))

        resumed = placed is not None or orphan_name is not None

        if placed is not None and not replace:
            # Verified placed version (journal-proven
            # revision, stored bytes re-hashed in this
            # operation): steps 7-8 below finish the record.
            pass
        elif orphan_name is not None:
            # Adopt the placed-but-unmanifested version: build
            # its manifest entry from the verified bytes. The
            # revision was journal-validated above (F-RT-5).
            revision = int(orphan_name.rsplit("__r", 1)[1]
                           .split(".")[0])
            placed = {"revision": revision,
                      "sha256_at_storage": pre_hash,
                      "stored_name": orphan_name,
                      "stored_at": _now(),
                      "provenance": provenance}
            entries = entries + [placed]
            hook("after_step6")
        else:
            # Steps 3-6: place the verified source bytes.
            # Two callers share this block:
            #   * fresh placement -- F057-06: the revision
            #     comes from the formal D4 issuer, at the
            #     moment the new placement is decided. Never
            #     from the manifest's existing entries (the
            #     pre-F057 max+1 computation was a second
            #     numbering authority).
            #   * re-placement (F-RT-6) -- a journal-proven
            #     manifest entry whose stored file is
            #     missing: the SAME already-issued revision
            #     and stored_name are reused; NO new number
            #     is issued and the existing manifest entry
            #     is kept as-is.
            if replace:
                revision = placed["revision"]
                stored_name = placed["stored_name"]
            else:
                # F-RT-8 (first half): the collision check
                # runs BEFORE the number is consumed. Peek
                # the issuer's next number from its
                # journal-verified counter; a manifest entry
                # already naming it refuses the ingest with
                # the journal left byte-unchanged -- a
                # refused ingest mints no journal state, so
                # the refusal can never legitimize the entry
                # that caused it. (Pre-fix this guard ran
                # after issue(), and the burned issuance
                # later adopted the forged body.)
                next_revision = \
                    self.revision_issuer.last_issued(
                        record_id) + 1
                if self._revision_entry_count(
                        entries, next_revision) > 0:
                    read.release()
                    raise IngestError(
                        "manifest already holds an entry "
                        "for %s revision %d, the revision "
                        "the issuer would issue next; "
                        "refusing BEFORE the number is "
                        "consumed, so this refusal mints no "
                        "journal state (F-RT-8)"
                        % (record_id, next_revision))
                # F-RT-8 (second half): the issuance is
                # bound to the verified source body, so the
                # journal itself records which body this
                # number was issued for.
                revision = self.revision_issuer.issue(
                    record_id, body_sha256=pre_hash)
                # F-RT-7 (second layer, retained): the
                # freshly issued revision must not already
                # be manifested. A manifest entry naming
                # the issuer's next number can only be a
                # forgery or the residue of a journal
                # rollback; appending the genuine entry
                # beside it would duplicate the revision.
                # Fail Closed (the burned number is a gap,
                # which D4 explicitly allows).
                if self._revision_entry_count(
                        entries, revision) > 0:
                    read.release()
                    raise IngestError(
                        "manifest already holds an entry "
                        "for %s revision %d, the revision "
                        "the issuer just issued; refusing "
                        "to append a duplicate entry for "
                        "an already-named revision (F-RT-7)"
                        % (record_id, revision))
                stored_name = "%s__r%d.bin" % (record_id,
                                               revision)
            # Step 3: temp file in staging, fsync its content.
            fd, tmp_name = tempfile.mkstemp(
                dir=str(self.staging), prefix=record_id + ".tmp-")
            tmp_path = Path(tmp_name)
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(data)
                    f.flush()
                    os.fsync(f.fileno())
                if obs is not None:
                    obs("file", str(tmp_path))
                # The temp entry's creation is persisted by the
                # staging directory fsync (plan 1.1 table).
                _fsync_dir(self.staging, obs)
                hook("after_step3")
                # Step 4 (F057-03): re-read through the capped
                # hash-only path and recompute.
                reread = read_hash(tmp_path)
                post_hash = (reread.sha256
                             if reread.status == "OK" else None)
                hook("after_step4")
                # Step 5: compare. Mismatch -> fail the ingest,
                # discard the temp, reflect nothing.
                if post_hash != pre_hash:
                    raise IngestError(
                        "post-storage hash %s != pre-storage "
                        "hash %s for %s; temp discarded, nothing "
                        "reflected" % (post_hash, pre_hash,
                                       record_id))
                hook("after_step5")
                # Step 6: atomic placement; never overwrite.
                final_path = self.storage / stored_name
                if final_path.exists():
                    raise IngestError(
                        "final location %s already exists; "
                        "versions are never overwritten"
                        % stored_name)
                os.replace(tmp_path, final_path)
                _fsync_dir(self.storage, obs)
                _fsync_dir(self.staging, obs)
            except BaseException:
                read.release()
                try:
                    if tmp_path.exists():
                        tmp_path.unlink()
                except OSError:
                    pass
                raise
            hook("after_step6")
            if not replace:
                placed = {"revision": revision,
                          "sha256_at_storage": pre_hash,
                          "stored_name": stored_name,
                          "stored_at": _now(),
                          "provenance": provenance}
                entries = entries + [placed]

        # The source body now lives in the storage layer (or
        # already did); the read result's retained reservation
        # is no longer needed.
        read.release()

        # Step 7: manifest update (temp + content fsync +
        # rename + dir fsync), via the shared discipline.
        manifest["records"][record_id] = entries
        _atomic_json_update(self.manifest_path, manifest, obs)
        hook("after_step7")

        # Step 8: catalog update LAST; only now ACTIVE.
        catalog = self._catalog()
        catalog["records"][record_id] = {
            "state": "ACTIVE",
            "current_revision": placed["revision"],
            "sha256": placed["sha256_at_storage"],
            "stored_name": placed["stored_name"],
            "activated_at": _now(),
        }
        _atomic_json_update(self.catalog_path, catalog, obs)
        hook("after_step8")
        return {"status": "resumed" if resumed else "ingested",
                "revision": placed["revision"],
                "sha256": pre_hash}
