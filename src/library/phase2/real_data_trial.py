"""Phase 2 lab: REAL-DATA small-subset ingestion trial + D6
measurement + D7 day-0 baseline.

Authorization: the user explicitly approved real-data use on
2030-01-04; the external reviewer approved conditionally in
design-review section 5 (order: F033 implementation ->
regressions -> subset ingestion -> D6 -> D7 start). F033-01 is
implemented (355/355 Phase 1, 76/76 Phase 2 synthetic).

Restrictions honoured (review R56 5.2):
  * designated subset only (see SUBSET below; grounds recorded
    in the report),
  * originals are NEVER modified -- the stored route copies via
    phase2/stored_ingest.py, the in_place route only reads,
  * no deletion / redaction of real data,
  * no PENDING_CLASSIFICATION auto-registration (this trial
    registers only the subset's own catalog records),
  * no quarantined items are involved or retrieved,
  * over-limit files are refused by the F033 caps, never passed
    by raising a cap,
  * failures are recorded as-is in the evidence JSON.

Ingestion target is the LAB trial store
(phase2/real_trial/), never the production directory.

Subcommands: ingest | d6 --route stored|in_place | baseline |
d6-storage-layer (E057-03: storage-layer read-back measurement
of the already-stored records; no ingestion)

F057 round (design-review): every read in this driver
goes through the approved capped components -- _sha256_file
via read_hash, the stored route via StoredIngestor sharing
this driver's StoredRevisionIssuer (F057-06) with
allowed-root validation (F057-03), the in_place route via
validate_allowed_path + expected_identity (F057-03/R017-04),
and the D6 stored route via read_hash.
"""
import hashlib
import json
import os
import resource
import statistics
import sys
import time
from datetime import datetime
from pathlib import Path

LAB = Path(__file__).resolve().parent.parent
PHASE1 = LAB / "phase1"
PHASE2 = LAB / "phase2"
sys.path.insert(0, str(PHASE1))
sys.path.insert(0, str(PHASE2))

from path_validation import (  # noqa: E402
    PathRefusedError, validate_allowed_path)
from read_consistency import (  # noqa: E402
    MAX_FILE_BYTES, RetainedMemoryAccount, create_in_place_parent_revision,
    read_consistent, read_hash)
from revision_issuance import StoredRevisionIssuer  # noqa: E402
from schema_v2 import validate_index, validate_parent_revision  # noqa: E402
from stored_ingest import StoredIngestor  # noqa: E402
from ulid_issuance import MonotonicULIDIssuer, ULIDRegistry  # noqa: E402

SOURCE_DIR = Path(os.environ.get(
    "TOSHOKAN_TRIAL_SOURCE_DIR",
    str(Path.home() / "library-sources")) )
TRIAL = PHASE2 / "real_trial"
EVIDENCE = PHASE2 / "evidence"
TAXONOMY_VERSION = "lib-tax-v1"

# --- Designated subset (smallest composition exercising both
# routes and both body modes, with size extremes):
# stored route (B + stored, daily logs): earliest, largest, and
# the first-ingestion day itself.
STORED_SUBSET = [
    SOURCE_DIR / "logs" / "log-0001.md",   # earliest log
    SOURCE_DIR / "logs" / "log-0002.md",   # largest log
    SOURCE_DIR / "logs" / "log-0003.md",   # most recent log
]
# in_place route (B + in_place, person/group files): the first
# person in the index, the largest and a small person file, the
# largest and a small group file.
IN_PLACE_SUBSET = [
    SOURCE_DIR / "people" / "person-a.md",
    SOURCE_DIR / "people" / "person-b.md",
    SOURCE_DIR / "people" / "person-c.md",
    SOURCE_DIR / "groups" / "group-a.md",
    SOURCE_DIR / "groups" / "group-b.md",
]


def _now():
    return datetime.now().astimezone().isoformat()


def _sha256_file(path):
    """SHA-256 of a file through the capped hash-only path
    (F057-03: pre/post hash measurements also go through the
    approved components -- a direct uncapped read here was
    one of the bypasses her repro named). Raises on a non-OK
    read: a measurement that could not be taken is never
    silently replaced by an uncapped one."""
    result = read_hash(path)
    if result.status != "OK":
        raise RuntimeError(
            "capped hash read of %s returned %s (%s)"
            % (path, result.status, result.detail))
    return result.sha256


def _fingerprint(path):
    st = os.stat(path)
    return {"path": str(path), "bytes": st.st_size,
            "mtime_ns": st.st_mtime_ns, "sha256": _sha256_file(path)}


def _classification(route_node, kind_node):
    prov_route = ("Ingestion route designated for the Phase 2 "
                  "real-data subset trial (operator approval "
                  "2030-01-04; design-review section 5). "
                  "Route is a mechanical property of the "
                  "ingestion act, not inferred from content.")
    prov_kind = ("Record kind from the source directory "
                 "location (mechanical path classification at "
                 "ingest; content not read for classification).")
    return {"axes": {
        "route": {
            "axis_id": "route", "node_id": route_node,
            "parent_node_id": "record",
            "taxonomy_version": TAXONOMY_VERSION,
            "classification_status": "CLASSIFIED",
            "rule_id": "LIB-INGEST-ROUTE-001",
            "provenance": prov_route},
        "record_kind": {
            "axis_id": "record_kind", "node_id": kind_node,
            "parent_node_id": "record",
            "taxonomy_version": TAXONOMY_VERSION,
            "classification_status": "CLASSIFIED",
            "rule_id": "LIB-INGEST-KIND-001",
            "provenance": prov_kind},
        "domain": {
            "axis_id": "domain", "node_id": None,
            "parent_node_id": None,
            "taxonomy_version": TAXONOMY_VERSION,
            "classification_status": "UNCLASSIFIED",
            "rule_id": None,
            "provenance": "Partial classification: no seed rule "
                          "reaches the domain axis for these "
                          "records at ingest; left UNCLASSIFIED "
                          "per the abstraction-ladder rule."},
    }}


def cmd_ingest():
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    TRIAL.mkdir(parents=True, exist_ok=True)
    subset = STORED_SUBSET + IN_PLACE_SUBSET
    before = {str(p): _fingerprint(p) for p in subset}

    registry = ULIDRegistry(TRIAL / "ulid_state",
                            anchor_path=TRIAL / "ulid_anchor.json")
    ulid_issuer = MonotonicULIDIssuer(registry)
    rev_issuer = StoredRevisionIssuer(
        TRIAL / "revision_state",
        anchor_path=TRIAL / "revision_anchor.json")
    # F057-06: the ingestor SHARES this issuer instance -- it
    # is the single D4 numbering authority. (Pre-F057 the
    # driver issued a revision here AND the ingestor computed
    # its own max+1; the two agreed only because every
    # ingestion was a first ingestion.) F057-03: sources must
    # validate inside the memory root and the capped read is
    # bound to the validated identity.
    ingestor = StoredIngestor(
        TRIAL / "store", revision_issuer=rev_issuer,
        allowed_source_roots=[SOURCE_DIR])

    records = []
    per_record = []

    # ---- stored route ----
    for src in STORED_SUBSET:
        rid = ulid_issuer.issue()
        result = ingestor.ingest(
            rid, src,
            provenance="Phase 2 real-data subset trial "
                       "2030-01-04; source %s" % src)
        revision = result["revision"]
        entry = [e for e in ingestor._manifest()["records"][rid]
                 if e["revision"] == result["revision"]][0]
        stored_path = ingestor.storage / entry["stored_name"]
        copy_hash = _sha256_file(stored_path)
        src_hash = _sha256_file(src)
        rec = {
            "record_id": rid,
            "source": {"system": "local_filesystem",
                       "resource_id": "memory/%s" % src.name,
                       "locator": "file://%s" % src},
            "search": {"title": src.name, "aliases": []},
            "state": "ACTIVE",
            "canonicality": "B",
            "body": {"mode": "stored",
                     "store_locator": str(stored_path),
                     "sha256_at_storage": entry["sha256_at_storage"],
                     "revision": entry["revision"],
                     "stored_at": entry["stored_at"]},
            "classification": _classification("stored", "daily_log"),
        }
        records.append(rec)
        per_record.append({
            "record_id": rid, "route": "stored", "source": str(src),
            "ingest_status": result["status"],
            "revision_issued": revision,
            "revision_stored": result["revision"],
            "sha256_source": src_hash,
            "sha256_frozen_copy": copy_hash,
            "hash_match": src_hash == copy_hash,
            "bytes": os.path.getsize(src),
        })

    # ---- in_place route ----
    for src in IN_PLACE_SUBSET:
        rid = ulid_issuer.issue()
        # F057-03 / R017-04: allowed-root validation first,
        # and the parent-revision read is bound to the
        # validated identity via expected_identity. (Pre-F057
        # this called create_in_place_parent_revision(src)
        # bare -- no validation, no identity binding.)
        try:
            validation = validate_allowed_path(src, [SOURCE_DIR])
        except PathRefusedError as exc:
            per_record.append({
                "record_id": rid, "route": "in_place",
                "source": str(src), "ingest_status": "FAILED",
                "read_status": "REFUSED",
                "detail": "allowed-root validation: %s" % exc})
            continue
        pr, hres = create_in_place_parent_revision(
            src, expected_identity=validation["identity"])
        if hres.status != "OK" or pr is None:
            per_record.append({
                "record_id": rid, "route": "in_place",
                "source": str(src), "ingest_status": "FAILED",
                "read_status": hres.status,
                "detail": hres.detail})
            continue
        pr_problems = validate_parent_revision(pr)
        kind_node = ("person_file" if "/people/" in str(src)
                     else "group_file")
        rec = {
            "record_id": rid,
            "source": {"system": "local_filesystem",
                       "resource_id": "memory/%s/%s" % (
                           src.parent.name, src.name),
                       "locator": "file://%s" % src},
            "search": {"title": src.name, "aliases": []},
            "state": "ACTIVE",
            "canonicality": "B",
            "body": {"mode": "in_place",
                     "locator": str(src),
                     "sha256_last_checked": pr["sha256"],
                     "sha256_last_checked_at": pr["checked_at"]},
            "classification": _classification("in_place", kind_node),
        }
        records.append(rec)
        per_record.append({
            "record_id": rid, "route": "in_place", "source": str(src),
            "ingest_status": "ingested",
            "read_status": hres.status,
            "parent_revision": pr,
            "parent_revision_problems": pr_problems,
            "parent_revision_single_read": (
                pr["sha256"] == hres.sha256
                and pr["checked_at"] == hres.read_completed_at),
            "sha256": pr["sha256"],
            "bytes": os.path.getsize(src),
        })

    index = {"schema_version": "2.0-g1", "snapshot_at": _now(),
             "records": records}
    catalog_path = TRIAL / "catalog_v2.json"
    catalog_path.write_text(
        json.dumps(index, ensure_ascii=False, indent=1),
        encoding="utf-8")
    kind, problems = validate_index(index)
    cross = ingestor.cross_check()

    after = {str(p): _fingerprint(p) for p in subset}
    originals_unchanged = all(
        before[k]["sha256"] == after[k]["sha256"]
        and before[k]["mtime_ns"] == after[k]["mtime_ns"]
        for k in before)

    out = {
        "kind": "REAL_DATA_SUBSET_INGESTION",
        "data": "REAL",
        "measured_at": _now(),
        "subset": {"stored": [str(p) for p in STORED_SUBSET],
                   "in_place": [str(p) for p in IN_PLACE_SUBSET]},
        "per_record": per_record,
        "catalog_validation": {"kind": kind, "problems": problems},
        "stored_cross_check": {
            "active": cross["active"],
            "incomplete": cross["incomplete"]},
        "originals_before": before,
        "originals_after": after,
        "originals_unchanged": originals_unchanged,
    }
    ev = EVIDENCE / "real_ingest_sample.json"
    ev.write_text(json.dumps(out, ensure_ascii=False, indent=1),
                  encoding="utf-8")
    print(json.dumps({"catalog_kind": kind, "problems": problems,
                      "originals_unchanged": originals_unchanged,
                      "records": len(records),
                      "evidence": str(ev)}, ensure_ascii=False))


def _route_files(route):
    if route == "stored":
        return sorted(SOURCE_DIR.glob("*.md"))
    people = sorted(p for p in (SOURCE_DIR / "people").glob("*.md")
                    if p.name != "INDEX.md")
    groups = sorted(p for p in (SOURCE_DIR / "groups").glob("*.md")
                    if p.name != "INDEX.md")
    return people + groups


def cmd_d6(route):
    paths = _route_files(route)
    account = RetainedMemoryAccount()
    rss_before = resource.getrusage(
        resource.RUSAGE_SELF).ru_maxrss
    per_file = []
    non_ok = []
    cpu0 = time.process_time()
    wall0 = time.perf_counter()
    for p in paths:
        t0 = time.perf_counter()
        if route == "stored":
            # F057-03: the capped hash-only path (this measures
            # the ORIGINALS' read load; the storage-layer
            # measurement her E057-03 required is the separate
            # d6-storage-layer subcommand below).
            res = read_hash(p)
            digest = res.sha256
            status, detail = res.status, res.detail
            nbytes = res.bytes_read
        else:
            res = read_hash(p, retained_account=account)
            status, detail = res.status, res.detail
            digest = res.sha256
            nbytes = res.bytes_read
        dt = time.perf_counter() - t0
        per_file.append({"locator": str(p),
                         "bytes": os.path.getsize(p),
                         "seconds": dt, "status": status,
                         "sha256": digest})
        if status != "OK":
            non_ok.append({"locator": str(p), "status": status,
                           "detail": detail})
    wall = time.perf_counter() - wall0
    cpu = time.process_time() - cpu0

    # Body-mode pass with the shared retained-memory account:
    # measures the F033 retained-memory behaviour on real sizes.
    body_account = RetainedMemoryAccount()
    body_wall0 = time.perf_counter()
    body_non_ok = []
    for p in paths:
        res = read_consistent(p, retained_account=body_account)
        if res.status != "OK":
            body_non_ok.append({"locator": str(p),
                                "status": res.status,
                                "detail": res.detail})
        res.release()
    body_wall = time.perf_counter() - body_wall0

    rss_after = resource.getrusage(
        resource.RUSAGE_SELF).ru_maxrss
    sizes = [f["bytes"] for f in per_file]
    slowest = max(per_file, key=lambda f: f["seconds"])
    out = {
        "kind": "D6_REAL_MEASUREMENT",
        "data": "REAL",
        "route": route,
        "measured_at": _now(),
        "method": ("read_hash() capped streaming read of the "
                   "ORIGINALS (stored route load measurement; "
                   "NOT a storage-layer integrity measurement "
                   "-- see E057-03 / the d6-storage-layer "
                   "subcommand)"
                   if route == "stored" else
                   "read_hash() hash-only streaming read under "
                   "the F033 caps (D5 consistent read)"),
        "per_file_cap_bytes": MAX_FILE_BYTES,
        "count": len(per_file),
        "total_wall_seconds": wall,
        "cpu_seconds": cpu,
        "cpu_load_ratio": (cpu / wall) if wall > 0 else None,
        "total_bytes": sum(sizes),
        "max_bytes": max(sizes),
        "median_bytes": statistics.median(sizes),
        "max_single_seconds": slowest["seconds"],
        "max_single_locator": slowest["locator"],
        "max_single_bytes": slowest["bytes"],
        "files_over_per_file_cap": sum(
            1 for s in sizes if s > MAX_FILE_BYTES),
        "non_ok": non_ok,
        "hash_account_peak_bytes": account.peak,
        "body_mode": {
            "total_wall_seconds": body_wall,
            "retained_account_peak_bytes": body_account.peak,
            "retained_account_cap_bytes": body_account.cap_bytes,
            "non_ok": body_non_ok},
        "peak_rss_kb_before": rss_before,
        "peak_rss_kb_after": rss_after,
        "peak_rss_kb_delta": rss_after - rss_before,
        "per_file": per_file,
    }
    ev = EVIDENCE / ("d6_real_%s_sample.json" % route)
    ev.write_text(json.dumps(out, ensure_ascii=False, indent=1),
                  encoding="utf-8")
    print(json.dumps(
        {k: out[k] for k in ("route", "count", "total_wall_seconds",
                             "cpu_load_ratio", "total_bytes",
                             "max_bytes", "max_single_seconds",
                             "peak_rss_kb_delta",
                             "hash_account_peak_bytes")},
        ensure_ascii=False))
    print("body retained peak:", body_account.peak,
          "non_ok:", len(non_ok) + len(body_non_ok),
          "evidence:", ev)


def cmd_d6_storage_layer():
    """E057-03 (design-review): the D6 additional
    measurement FROM THE STORAGE LAYER. The 057 submission's
    stored-route D6 measured reads of the ORIGINALS; her
    ruling accepts those figures only as original-read load.
    This subcommand measures the path the D6 plan actually
    targeted: reading the already-stored records BACK from
    the trial store's storage layer and verifying each
    against the manifest's sha256_at_storage, through the
    capped hash-only read. It measures EXISTING lab holdings
    only -- it ingests nothing."""
    store = TRIAL / "store"
    mres = read_consistent(store / "manifest.json",
                           parse=json.loads)
    if mres.status != "OK":
        raise SystemExit("manifest read failed: %s (%s)"
                         % (mres.status, mres.detail))
    manifest = mres.parsed
    entries = []
    for rid, versions in sorted(
            manifest["records"].items()):
        for e in versions:
            entries.append((rid, e))
    account = RetainedMemoryAccount()
    rss_before = resource.getrusage(
        resource.RUSAGE_SELF).ru_maxrss
    per_file = []
    cpu0 = time.process_time()
    wall0 = time.perf_counter()
    for rid, e in entries:
        stored_path = store / "storage" / e["stored_name"]
        t0 = time.perf_counter()
        res = read_hash(stored_path, retained_account=account)
        dt = time.perf_counter() - t0
        per_file.append({
            "record_id": rid,
            "revision": e["revision"],
            "stored_name": e["stored_name"],
            "locator": str(stored_path),
            "bytes": (res.size if res.status == "OK"
                      else os.path.getsize(stored_path)),
            "seconds": dt,
            "status": res.status,
            "detail": res.detail,
            "sha256_storage_layer": res.sha256,
            "sha256_at_storage": e["sha256_at_storage"],
            "hash_match": (res.status == "OK"
                           and res.sha256
                           == e["sha256_at_storage"]),
            "total_bytes_read": res.total_bytes_read,
        })
    wall = time.perf_counter() - wall0
    cpu = time.process_time() - cpu0
    rss_after = resource.getrusage(
        resource.RUSAGE_SELF).ru_maxrss
    out = {
        "kind": "D6_STORAGE_LAYER_MEASUREMENT",
        "evidence_for": "E057-03 (design-review)",
        "data": "REAL (existing lab trial holdings only; "
                "no new ingestion)",
        "measured_at": _now(),
        "method": ("read_hash() capped hash-only streaming "
                   "read of each stored body FROM the storage "
                   "layer (phase2/real_trial/store/storage), "
                   "verified against the manifest's "
                   "sha256_at_storage; manifest itself read "
                   "via read_consistent(parse=json.loads)"),
        "per_file_cap_bytes": MAX_FILE_BYTES,
        "count": len(per_file),
        "all_hash_match": all(f["hash_match"] for f in per_file),
        "total_wall_seconds": wall,
        "cpu_seconds": cpu,
        "cpu_load_ratio": (cpu / wall) if wall > 0 else None,
        "total_bytes": sum(f["bytes"] for f in per_file),
        "max_single_seconds": max(f["seconds"] for f in per_file),
        "retained_account_peak_bytes": account.peak,
        "peak_rss_kb_before": rss_before,
        "peak_rss_kb_after": rss_after,
        "peak_rss_kb_delta": rss_after - rss_before,
        "per_file": per_file,
    }
    ev = EVIDENCE / "d6_storage_layer_sample.json"
    ev.write_text(json.dumps(out, ensure_ascii=False, indent=1),
                  encoding="utf-8")
    print(json.dumps(
        {"count": out["count"],
         "all_hash_match": out["all_hash_match"],
         "total_wall_seconds": wall,
         "total_bytes": out["total_bytes"],
         "evidence": str(ev)}, ensure_ascii=False))


def cmd_baseline():
    sys.path.insert(0, str(PHASE2))
    from d7_daily_snapshot import take_snapshot
    row = take_snapshot(day_index=0, append=True)
    print(json.dumps(row, ensure_ascii=False))


if __name__ == "__main__":
    cmd = sys.argv[1]
    if cmd == "ingest":
        cmd_ingest()
    elif cmd == "d6":
        route = sys.argv[sys.argv.index("--route") + 1]
        cmd_d6(route)
    elif cmd == "d6-storage-layer":
        cmd_d6_storage_layer()
    elif cmd == "baseline":
        cmd_baseline()
    else:
        raise SystemExit("unknown subcommand %r" % cmd)
