"""Bundled verifier for formal librarian indexes (schema 1.0-g1).

The consultation engine's formal entrance accepts only indexes
carrying schema_version "1.0-g1", and only after the index passes
this verification (Fail Closed: any problem makes the whole index
UNAVAILABLE; there is no partial acceptance).

This module is the reference implementation of that contract. It
checks, for the whole index:

  * the top-level shape (no unexpected fields);
  * record_id uniqueness;
  * the closed state vocabulary (ACTIVE / MISSING / STALE);
  * the classification vocabularies (domain_id / asset_kind below;
    owner_id is operator-defined and is checked for non-blankness);
  * per-source-system record_id and locator shapes;
  * search.aliases being a list of strings;
  * no unexpected fields at any level.

verify(index) returns {"ok": True, "record_count": n} on success
and raises ValueError listing the problems otherwise.

The vocabularies are part of the contract: an installation whose
classification dictionary grows new domain/kind values extends
DOMAIN_VOCAB / ASSET_KIND_VOCAB here, in step with the dictionary.
"""
from __future__ import annotations

import re

INDEX_SCHEMA = "1.0-g1"
VALID_STATES = ("ACTIVE", "MISSING", "STALE")

DOMAIN_VOCAB = {
    "operations", "design", "personal", "finance", "reference",
    "study", "health", "unclassified",
}
ASSET_KIND_VOCAB = {
    "mechanism", "rule", "document", "data", "unclassified",
}
OWNER_UNKNOWN = "unassigned"

INDEX_FIELDS = {"schema_version", "snapshot_at", "source_mode",
                "last_observations", "records"}
RECORD_FIELDS = {"record_id", "source", "search", "state",
                 "classification", "classification_error",
                 "indexed_at", "missing_checks"}
SOURCE_FIELDS = {"system", "resource_id", "path", "branch",
                 "revision", "locator"}
SEARCH_FIELDS = {"title", "aliases"}
CLASSIFICATION_FIELDS = {"owner_id", "domain_id", "asset_kind",
                         "rule_id"}

_NOTION_ID = re.compile(r"^[0-9a-f]{32}$")
_GITHUB_RESOURCE = re.compile(r"^[^/\s]+/[^/\s]+$")


def _shape_problems(record):
    """Per-source-system record_id / locator shape checks."""
    problems = []
    source = record["source"]
    system = source["system"]
    rid = record["record_id"]
    resource_id = source.get("resource_id")
    locator = source.get("locator")
    if not isinstance(locator, str) or not locator:
        problems.append("%s: source.locator missing" % rid)
        return problems
    if system == "notion":
        if not isinstance(resource_id, str) \
                or not _NOTION_ID.match(resource_id):
            problems.append(
                "%s: notion resource_id is not a 32-hex page id" % rid)
        if rid != "notion:%s" % resource_id:
            problems.append(
                "%s: record_id does not match notion resource_id" % rid)
        if locator != "https://www.notion.so/%s" % resource_id:
            problems.append("%s: notion locator shape mismatch" % rid)
    elif system == "github":
        if not isinstance(resource_id, str) \
                or not _GITHUB_RESOURCE.match(resource_id):
            problems.append(
                "%s: github resource_id is not owner/repo" % rid)
        prefix = "github:%s:" % resource_id
        if not rid.startswith(prefix) or rid == prefix:
            problems.append(
                "%s: record_id does not match github resource/path" % rid)
        if not locator.startswith("https://github.com/%s/" % resource_id):
            problems.append("%s: github locator shape mismatch" % rid)
    else:
        if not rid.startswith(system + ":"):
            problems.append(
                "%s: record_id does not start with its system name" % rid)
    return problems


def verify(index):
    """Verify a formal 1.0-g1 index. Returns a summary dict on
    success; raises ValueError on any contract violation."""
    problems = []
    if not isinstance(index, dict):
        raise ValueError("index is not an object")
    extra = set(index) - INDEX_FIELDS
    if extra:
        problems.append("unexpected index fields: %r" % sorted(extra))
    if index.get("schema_version") != INDEX_SCHEMA:
        problems.append("schema_version is %r, expected %r"
                        % (index.get("schema_version"), INDEX_SCHEMA))
    records = index.get("records")
    if not isinstance(records, list):
        raise ValueError("index.records is not a list")
    seen = set()
    for i, record in enumerate(records):
        where = "records[%d]" % i
        if not isinstance(record, dict):
            problems.append(where + ": not an object")
            continue
        extra = set(record) - RECORD_FIELDS
        if extra:
            problems.append("%s: unexpected fields %r"
                            % (where, sorted(extra)))
        rid = record.get("record_id")
        if not isinstance(rid, str) or not rid:
            problems.append(where + ": record_id missing")
            continue
        if rid in seen:
            problems.append(where + ": duplicate record_id " + rid)
        seen.add(rid)
        if record.get("state") not in VALID_STATES:
            problems.append("%s: state %r not in %r"
                            % (where, record.get("state"), VALID_STATES))
        source = record.get("source")
        if not isinstance(source, dict):
            problems.append(where + ": source missing")
            continue
        extra = set(source) - SOURCE_FIELDS
        if extra:
            problems.append("%s: unexpected source fields %r"
                            % (where, sorted(extra)))
        if not isinstance(source.get("system"), str) \
                or not source["system"]:
            problems.append(where + ": source.system missing")
            continue
        problems.extend(_shape_problems(record))
        search = record.get("search")
        if not isinstance(search, dict):
            problems.append(where + ": search missing")
        else:
            extra = set(search) - SEARCH_FIELDS
            if extra:
                problems.append("%s: unexpected search fields %r"
                                % (where, sorted(extra)))
            if not isinstance(search.get("title"), str) \
                    or not search["title"].strip():
                problems.append(where + ": search.title missing/empty")
            aliases = search.get("aliases", [])
            if not isinstance(aliases, list) \
                    or not all(isinstance(a, str) for a in aliases):
                problems.append(where + ": search.aliases invalid")
        classification = record.get("classification")
        if not isinstance(classification, dict):
            problems.append(where + ": classification missing")
        else:
            extra = set(classification) - CLASSIFICATION_FIELDS
            if extra:
                problems.append(
                    "%s: unexpected classification fields %r"
                    % (where, sorted(extra)))
            domain = classification.get("domain_id")
            if domain not in DOMAIN_VOCAB:
                problems.append("%s: domain_id %r outside vocabulary"
                                % (where, domain))
            kind = classification.get("asset_kind")
            if kind not in ASSET_KIND_VOCAB:
                problems.append("%s: asset_kind %r outside vocabulary"
                                % (where, kind))
            owner = classification.get("owner_id")
            if not isinstance(owner, str) or not owner.strip():
                problems.append(where + ": owner_id missing/blank")
            rule_id = classification.get("rule_id")
            if rule_id is not None and not isinstance(rule_id, str):
                problems.append(where + ": rule_id not a string/null")
        if record.get("classification_error") is not None \
                and not isinstance(record.get("classification_error"), str):
            problems.append(where + ": classification_error invalid")
        mc = record.get("missing_checks")
        if not isinstance(mc, int) or isinstance(mc, bool) or mc < 0:
            problems.append(where + ": missing_checks invalid")
    if problems:
        raise ValueError("index verification failed: "
                         + "; ".join(problems[:10])
                         + (" (+%d more)" % (len(problems) - 10)
                            if len(problems) > 10 else ""))
    return {"ok": True, "record_count": len(records)}
