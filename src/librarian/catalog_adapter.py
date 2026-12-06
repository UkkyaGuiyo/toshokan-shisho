"""Connection adapter: library catalog 2.0-g1 -> LIB-L1 index.

The LIB-L1 engine (consult_engine.py) consumes
an index in the G0/G2 record shape (flat classification fields
owner_id / domain_id / asset_kind). The production library catalog
(catalog_v2.json in the store directory) is schema 2.0-g1: axes
under classification.axes{route, record_kind|asset_kind, domain,
owner}, canonicality, body.mode, and partial_records embedded in
parents. This adapter projects the 2.0 catalog into the record shape
the engine reads. It is READ-ONLY against the production catalog:
it never writes to the store, and the projection is an in-memory /
on-disk copy the tests work on.

Entrance honesty (read before use): the engine's CERTIFIED formal
entrance accepts only schema_version "1.0-g1" and then runs the G2
verify(), which is contractually bound to the G0 snapshot universe
(it hard-codes notion/github G0 record-id shapes and the closed G2
classification vocabularies). A 2.0 projection therefore CANNOT pass
the formal entrance, and labeling it "1.0-g1" would be a false claim
about its provenance. This adapter instead:

  * validates the 2.0 input itself, Fail Closed (AdapterRefusal on
    any contract violation -- see validate_catalog);
  * carries schema_version "2.0-g1" truthfully on the projection;
  * is consumed through the engine's structural entrance
    (Consultation(..., test_only=True)), i.e. every structural check
    of index_unavailable_reason still runs; only the version gate
    that belongs to the G0 contract is replaced by this adapter's
    own 2.0 validation.

Note: this adapter is the connection layer between the two
schema generations; its validation contract is validate_catalog()
below, independent of the engine's formal entrance.

Mapping table (2.0-g1 -> engine projection):

  record_id                       -> record_id            verbatim
  source.system                   -> source.system        verbatim
  source.resource_id              -> source.resource_id   verbatim
  source.locator                  -> source.locator       verbatim
  source.path (github records)    -> source.path          verbatim
  source.resource_id              -> source.path          for
      (local_filesystem, hosted_workspace)                these
      systems resource_id IS the path-like identifier, so the
      path_prefix axis and path terms work as in the G0 shape
  (notion records)                -> source.path omitted  resource_id
      is a page id, not a path; path_prefix stays UNKNOWN
      (engine safe side: never excluded by a path answer)
  search.title, search.aliases    -> search.*             verbatim
  state                           -> state                verbatim
      (adapter enforces the closed vocabulary ACTIVE/MISSING/STALE)
  axes.owner CLASSIFIED           -> classification.owner_id
                                                          node_id verbatim
  axes.owner absent / UNCLASSIFIED-> classification.owner_id
      = "unassigned"  (the G2 sentinel for owner-unknown; the
      engine treats it as UNKNOWN -- kept on both sides of a
      question, never offered as a question value)
  axes.domain CLASSIFIED          -> classification.domain_id
                                                          node_id verbatim
  axes.domain absent/UNCLASSIFIED -> classification.domain_id
      = "unclassified" (same sentinel convention)
  axes.asset_kind CLASSIFIED      -> classification.asset_kind
      (legacy migrated records)                           node_id verbatim
  axes.record_kind CLASSIFIED     -> classification.asset_kind
      (native 2.0 records)        the kind axis occupies the
      engine's kind slot; the two value sets were verified
      disjoint on the real catalog (legacy {mechanism, rule,
      document} vs native {daily_log, person_file, ...}), so no
      value collision occurs in practice; provenance differs
      (l1-tax-legacy vs lib-tax-v1) and is recorded in
      the projection report
  kind-supplying axis's rule_id   -> classification.rule_id
  axes.domain UNCLASSIFIED        -> (nothing)            a record
      whose domain axis is UNCLASSIFIED acquires NO domain by
      inference -- the sentinel is the honest value

Not projected (no field exists in the engine contract; the data
stays in the production catalog and is simply invisible to L1):

  canonicality (A/B)              -- not projected
  body.mode (stored/in_place/none) and body locators/hashes
                                  -- not projected (L1 is the
      metadata-only arrival layer; bodies are out of its scope)
  axes.route (stored/in_place/locator)
                                  -- not projected: the certified
      rule base fixes the axis set (source.system, path_prefix,
      domain_id, owner_id, asset_kind, title_term); adding an
      axis would change the measured rule base. Recorded as a
      known narrowing loss in the connection report.
  partial_records[] (line-range views into a parent record)
                                  -- not projected as records:
      a partial has no title/aliases of its own (it is a
      line-range view into its parent), so it cannot be seeded
      or returned by L1. Partials remain reachable only through
      their parent record in this connection. Counted in the
      projection report.

The adapter never invents a classification: an axis that is
UNCLASSIFIED in 2.0 becomes the engine's UNKNOWN sentinel, never a
guessed value.

Crawler overlay (exception self-declaration): the catalog
crawler (src/crawler/catalog_crawler.py) patrols the store and
keeps its own state in its state directory (observed manifest +
quarantine registry, per docs/specs/quarantine_registry_spec.md).
When that state directory exists, project_catalog() consults it:

  * records under QUARANTINED / PROCESSING in the quarantine
    registry are excluded from the projection silently (the
    registry is the access-prohibition canon; the engine itself
    is unchanged and never sees them);
  * a record the crawler observed as STALE or MISSING is
    projected with that state even when the catalog still says
    ACTIVE (downgrade only -- the crawler never clears a state,
    C086-04; the catalog record itself is not modified);
  * if the crawler state is present but unreadable or malformed,
    AdapterRefusal is raised (Fail Closed, quarantine spec S4):
    the librarian then surfaces UNAVAILABLE instead of answering
    as if healthy. That refusal IS the query-time self-report
    channel for infrastructure-level anomalies.

When the state directory does not exist at all, the projection is
the pre-overlay behavior (no crawler has been deployed).
"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path

CATALOG_SCHEMA = "2.0-g1"
VALID_STATES = ("ACTIVE", "MISSING", "STALE")
VALID_BODY_MODES = ("stored", "in_place", "none")
VALID_CANONICALITY = ("A", "B")
PATH_FROM_RESOURCE_SYSTEMS = ("local_filesystem", "hosted_workspace")

OWNER_UNKNOWN = "unassigned"        # G2 sentinel (engine UNKNOWN)
DOMAIN_UNKNOWN = "unclassified"     # G2 sentinel (engine UNKNOWN)
KIND_UNKNOWN = "unclassified"       # G2 sentinel (engine UNKNOWN)


class AdapterRefusal(Exception):
    """Fail Closed: the catalog does not meet the 2.0-g1 contract
    this adapter is written against. No projection is produced."""


_PACKAGE_ROOT = Path(__file__).resolve().parents[2]
CRAWLER_STATE_DIR = Path(os.environ.get(
    "TOSHOKAN_CRAWLER_STATE_DIR",
    str(_PACKAGE_ROOT / "var" / "crawler_state")) )


def _load_crawler_overlay():
    """Read the crawler's quarantine registry + observed manifest.

    Returns None when no crawler state directory exists (overlay
    inactive). Returns (quarantined_ids, observed_records) when
    present and valid. Raises AdapterRefusal when the state is
    present but unreadable/malformed -- Fail Closed per the
    quarantine registry spec: no path proceeds without the
    registry."""
    if not CRAWLER_STATE_DIR.is_dir():
        return None
    try:
        quarantine = json.loads(
            (CRAWLER_STATE_DIR / "quarantine_registry.json")
            .read_text(encoding="utf-8"))
        entries = quarantine["entries"]
        if not isinstance(entries, list):
            raise ValueError("quarantine entries not a list")
        quarantined = set()
        for e in entries:
            if not isinstance(e, dict) or not e.get("record_id") \
                    or e.get("status") not in (
                        "QUARANTINED", "PROCESSING", "RELEASED"):
                raise ValueError("quarantine entry malformed")
            if e["status"] in ("QUARANTINED", "PROCESSING"):
                quarantined.add(e["record_id"])
        observed = json.loads(
            (CRAWLER_STATE_DIR / "observed_manifest.json")
            .read_text(encoding="utf-8"))
        obs_records = observed["records"]
        if not isinstance(obs_records, dict):
            raise ValueError("observed manifest records not an object")
    except Exception as exc:  # noqa: BLE001 - any failure is Fail Closed
        raise AdapterRefusal(
            "crawler state present but unreadable/invalid "
            "(Fail Closed): %s" % exc)
    return quarantined, obs_records


def validate_catalog(catalog):
    """Structural validation of the 2.0-g1 catalog. Returns a list
    of problems; empty means the catalog is projectable."""
    problems = []
    if not isinstance(catalog, dict):
        return ["catalog is not an object"]
    if catalog.get("schema_version") != CATALOG_SCHEMA:
        problems.append(
            "schema_version is %r, this adapter accepts only %r "
            "(Fail Closed)" % (catalog.get("schema_version"),
                               CATALOG_SCHEMA))
    records = catalog.get("records")
    if not isinstance(records, list):
        problems.append("catalog.records is not a list")
        return problems
    seen = set()
    for i, r in enumerate(records):
        where = "records[%d]" % i
        if not isinstance(r, dict):
            problems.append(where + ": not an object")
            continue
        rid = r.get("record_id")
        if not isinstance(rid, str) or not rid:
            problems.append(where + ": record_id missing/not a string")
        elif rid in seen:
            problems.append(where + ": duplicate record_id " + rid)
        else:
            seen.add(rid)
        source = r.get("source")
        if not isinstance(source, dict):
            problems.append(where + ": source missing")
        else:
            for field in ("system", "resource_id", "locator"):
                if not isinstance(source.get(field), str) \
                        or not source[field]:
                    problems.append(
                        "%s: source.%s missing/not a string"
                        % (where, field))
            if "path" in source and source["path"] is not None \
                    and not isinstance(source["path"], str):
                problems.append(where + ": source.path not a string")
        search = r.get("search")
        if not isinstance(search, dict) \
                or not isinstance(search.get("title"), str) \
                or not search["title"].strip():
            problems.append(where + ": search.title missing/empty")
        elif "aliases" in search:
            if not isinstance(search["aliases"], list) or \
                    not all(isinstance(a, str)
                            for a in search["aliases"]):
                problems.append(where + ": search.aliases invalid")
        if r.get("state") not in VALID_STATES:
            problems.append(where + ": state %r not in %r"
                            % (r.get("state"), VALID_STATES))
        if "canonicality" in r \
                and r["canonicality"] not in VALID_CANONICALITY:
            problems.append(where + ": canonicality %r invalid"
                            % (r["canonicality"],))
        body = r.get("body")
        if not isinstance(body, dict) \
                or body.get("mode") not in VALID_BODY_MODES:
            problems.append(where + ": body.mode %r not in %r"
                            % (isinstance(body, dict)
                               and body.get("mode"), VALID_BODY_MODES))
        classification = r.get("classification")
        if not isinstance(classification, dict) \
                or not isinstance(classification.get("axes"), dict):
            problems.append(where + ": classification.axes missing")
        else:
            for axis_id, axis in classification["axes"].items():
                if not isinstance(axis, dict):
                    problems.append("%s: axis %s not an object"
                                    % (where, axis_id))
                    continue
                status = axis.get("classification_status")
                if status not in ("CLASSIFIED", "UNCLASSIFIED"):
                    problems.append(
                        "%s: axis %s classification_status %r"
                        % (where, axis_id, status))
                if status == "CLASSIFIED" \
                        and not isinstance(axis.get("node_id"), str):
                    problems.append(
                        "%s: axis %s CLASSIFIED but node_id "
                        "not a string" % (where, axis_id))
        partials = r.get("partial_records")
        if partials is not None:
            if not isinstance(partials, list) or not all(
                    isinstance(p, dict)
                    and isinstance(p.get("partial_record_id"), str)
                    for p in partials):
                problems.append(where + ": partial_records malformed")
    return problems


def _axis_value(axes, axis_id):
    """(node_id, rule_id) when the axis is CLASSIFIED with a string
    node_id, else (None, None). Never infers."""
    axis = axes.get(axis_id)
    if not isinstance(axis, dict):
        return None, None
    if axis.get("classification_status") != "CLASSIFIED":
        return None, None
    node = axis.get("node_id")
    if not isinstance(node, str):
        return None, None
    return node, axis.get("rule_id")


def project_record(record, snapshot_at):
    axes = record["classification"]["axes"]
    owner, _owner_rule = _axis_value(axes, "owner")
    domain, _domain_rule = _axis_value(axes, "domain")
    kind, kind_rule = _axis_value(axes, "asset_kind")
    if kind is None:
        kind, kind_rule = _axis_value(axes, "record_kind")
    source = {"system": record["source"]["system"],
              "resource_id": record["source"]["resource_id"],
              "locator": record["source"]["locator"]}
    if isinstance(record["source"].get("path"), str):
        source["path"] = record["source"]["path"]
    elif record["source"]["system"] in PATH_FROM_RESOURCE_SYSTEMS:
        source["path"] = record["source"]["resource_id"]
    projected = {
        "record_id": record["record_id"],
        "source": source,
        "search": {"title": record["search"]["title"],
                   "aliases": list(record["search"].get("aliases")
                                   or [])},
        "state": record["state"],
        "classification": {
            "owner_id": owner if owner is not None else OWNER_UNKNOWN,
            "domain_id": domain if domain is not None
            else DOMAIN_UNKNOWN,
            "asset_kind": kind if kind is not None else KIND_UNKNOWN,
            "rule_id": kind_rule,
        },
        "classification_error": None,
        "indexed_at": snapshot_at,
        "missing_checks": 0,
    }
    return projected


def project_catalog(catalog):
    """Project a validated 2.0-g1 catalog into the engine's index
    shape. Returns (index, report). Raises AdapterRefusal on any
    contract violation. The input catalog is not mutated."""
    problems = validate_catalog(catalog)
    if problems:
        raise AdapterRefusal("; ".join(problems[:5])
                             + (" (+%d more)" % (len(problems) - 5)
                                if len(problems) > 5 else ""))
    snapshot_at = catalog.get("snapshot_at")
    pairs = [(r, project_record(r, snapshot_at))
             for r in catalog["records"]]
    # Crawler overlay: quarantine exclusion + state downgrade only.
    overlay = _load_crawler_overlay()
    overlay_report = {"active": overlay is not None,
                      "quarantined_excluded": 0,
                      "downgraded_stale": 0,
                      "downgraded_missing": 0}
    if overlay is not None:
        quarantined_ids, observed = overlay
        kept = []
        for src, proj in pairs:
            rid = src["record_id"]
            if rid in quarantined_ids:
                overlay_report["quarantined_excluded"] += 1
                continue
            obs_state = (observed.get(rid) or {}).get(
                "observed_state")
            if proj["state"] == "ACTIVE" and obs_state in (
                    "STALE", "MISSING"):
                proj["state"] = obs_state
                overlay_report["downgraded_"
                               + obs_state.lower()] += 1
            kept.append((src, proj))
        pairs = kept
    records = [proj for _src, proj in pairs]
    index = {"schema_version": catalog["schema_version"],
             "snapshot_at": snapshot_at,
             "records": records}
    # Projection report: counts of every mapping decision, so the
    # projection is auditable against the source catalog.
    from collections import Counter
    report = {
        "source_schema_version": catalog["schema_version"],
        "source_snapshot_at": snapshot_at,
        "records_in": len(catalog["records"]),
        "records_out": len(records),
        "by_source_system": dict(Counter(
            r["source"]["system"] for r in records)),
        "owner_classified": sum(
            1 for r in records
            if r["classification"]["owner_id"] != OWNER_UNKNOWN),
        "domain_classified": sum(
            1 for r in records
            if r["classification"]["domain_id"] != DOMAIN_UNKNOWN),
        "kind_classified": sum(
            1 for r in records
            if r["classification"]["asset_kind"] != KIND_UNKNOWN),
        "kind_from_asset_kind_axis": 0,
        "kind_from_record_kind_axis": 0,
        "path_from_source_path": 0,
        "path_from_resource_id": 0,
        "path_omitted": 0,
        "crawler_overlay": overlay_report,
        "partials_not_projected": 0,
        "partial_parents": 0,
    }
    for src, proj in pairs:
        axes = src["classification"]["axes"]
        ak, _ = _axis_value(axes, "asset_kind")
        rk, _ = _axis_value(axes, "record_kind")
        if ak is not None:
            report["kind_from_asset_kind_axis"] += 1
        elif rk is not None:
            report["kind_from_record_kind_axis"] += 1
        if isinstance(src["source"].get("path"), str):
            report["path_from_source_path"] += 1
        elif src["source"]["system"] in PATH_FROM_RESOURCE_SYSTEMS:
            report["path_from_resource_id"] += 1
        else:
            report["path_omitted"] += 1
        partials = src.get("partial_records") or []
        if partials:
            report["partial_parents"] += 1
            report["partials_not_projected"] += len(partials)
    return index, report


def load_catalog_index(catalog_path):
    """Read a 2.0-g1 catalog file (read-only) and project it.
    Returns (index, report)."""
    catalog = json.loads(Path(catalog_path).read_text(encoding="utf-8"))
    return project_catalog(catalog)


if __name__ == "__main__":
    import sys
    idx, rep = load_catalog_index(
        sys.argv[1] if len(sys.argv) > 1
        else str(Path(__file__).resolve().parents[2]
                 / "samples" / "sample_catalog_v2.json"))
    print(json.dumps(rep, ensure_ascii=False, indent=1))
    print("projected records:", len(idx["records"]))
