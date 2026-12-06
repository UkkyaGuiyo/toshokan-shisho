"""Librarian L2 relations prototype (link layer only). Stdlib only.

Scope (design draft v1.6 section 3/4, LIB-L2; design-review-R permission:
design and isolated prototype permitted):

  Relations between index records -- which record points at which
  other record, as what kind of reference -- are held as metadata
  only: the two record_ids, a relation type from a small controlled
  vocabulary, and the basis for asserting the link. No document body,
  summary, meaning representation, or intra-document relation graph
  is stored (C081-01): for external records (Notion / GitHub / ...)
  only the catalog entry and inter-record references are held. The
  rhetorical-relation vocabulary of the understanding layer (L3) is a
  different dictionary and is deliberately NOT mixed in here.

  Traversal is deterministic and bounded: neighbours are returned in
  (relation_type, record_id) order, depth is capped, cycles are cut
  by a visited set, and the number of returned links is capped. A
  link whose endpoint is missing from the index, or whose target is
  MISSING, is never silently followed (Fail Closed): it is reported
  by validate_relations() and skipped by traversal.

The relation base is an external, versioned file, like the rule
base. This module never writes to it.
"""
from __future__ import annotations

import json
from pathlib import Path

from consult_engine import return_record

# Controlled vocabulary of INTER-RECORD reference types (design v1.6
# section 3 examples: decision -> basis document, design -> audit
# reply, artifact -> its generator). Rhetorical relations (REASON /
# CAUSE / RESULT / ...) belong to the L3 understanding layer and are
# not valid values here.
RELATION_TYPES = ("references", "basis_for", "audited_by", "generated_from")

# Traversal bounds. Depth 1 is the consultation use (attach the
# neighbours of a FOUND record); deeper walks are for inspection and
# are hard-capped so a relation graph can never make a consultation
# unbounded.
MAX_RELATION_DEPTH = 3
MAX_RELATED_RETURNED = 10


class RelationBase:
    """External, versioned relation file. Never written by the engine."""

    def __init__(self, data):
        if not isinstance(data, dict) or data.get("schema_version") != "1.0-l2":
            raise ValueError("relation base schema mismatch")
        self.data = data
        self.version = data.get("version")
        self.relations = []
        seen = set()
        for rel in data.get("relations", []):
            if not isinstance(rel, dict):
                raise ValueError("relation is not an object")
            for field in ("from", "to", "type"):
                if not isinstance(rel.get(field), str) or not rel[field]:
                    raise ValueError("relation without %s" % field)
            if rel["type"] not in RELATION_TYPES:
                raise ValueError("unknown relation type: " + rel["type"])
            if not rel.get("basis"):
                # Like seed rules: a link without a stated basis for
                # asserting it is not admitted (no basis-free links).
                raise ValueError("relation without basis: %s -> %s"
                                 % (rel["from"], rel["to"]))
            key = (rel["from"], rel["to"], rel["type"])
            if key in seen:
                raise ValueError("duplicate relation: %r" % (key,))
            seen.add(key)
            self.relations.append({"from": rel["from"], "to": rel["to"],
                                   "type": rel["type"],
                                   "basis": rel["basis"]})

    @classmethod
    def load(cls, path):
        return cls(json.loads(Path(path).read_text(encoding="utf-8")))

    def adjacency(self):
        """record_id -> list of (direction, other_id, type, basis).

        direction "out" means this record points at the other;
        "in" means the other points at this record. Lists are sorted
        by (type, other_id, direction) so traversal is deterministic.
        """
        adj = {}
        for rel in self.relations:
            adj.setdefault(rel["from"], []).append(
                ("out", rel["to"], rel["type"], rel["basis"]))
            adj.setdefault(rel["to"], []).append(
                ("in", rel["from"], rel["type"], rel["basis"]))
        for rows in adj.values():
            rows.sort(key=lambda r: (r[2], r[1], r[0]))
        return adj


def validate_relations(base, index):
    """Structural check of a relation base against an index.

    Returns a list of problem strings (empty when clean). A relation
    is a problem when an endpoint is absent from the index or is
    MISSING: such a link must not be followed, and the discrepancy is
    surfaced rather than hidden (Fail Closed).
    """
    by_id = {r["record_id"]: r for r in index["records"]}
    problems = []
    for rel in base.relations:
        for endpoint in (rel["from"], rel["to"]):
            target = by_id.get(endpoint)
            if target is None:
                problems.append("dangling endpoint (not in index): %s (%s -> %s)"
                                % (endpoint, rel["from"], rel["to"]))
            elif target["state"] == "MISSING":
                problems.append("endpoint is MISSING: %s (%s -> %s)"
                                % (endpoint, rel["from"], rel["to"]))
    return problems


def related_records(base, index, record_id, depth=1):
    """Neighbours of one record, following relation links.

    Returns (entries, total): entries is a capped list of metadata-only
    record views (the same view the L1 engine returns), each annotated
    with the link that reaches it:
      relation_type, direction ("out"/"in" from the start record's
      point of view at depth 1; the immediate link's own direction at
      greater depth), basis (why the link is asserted -- the ground
      the caller can check), and path (the record_id chain from the
      start record). total is the full number of distinct neighbours
      found before the return cap, so a cut is visible to the caller.

    Links to records absent from the index or in state MISSING are
    not followed. STALE targets are followed but their view carries
    their state, so the caller sees the reference is old.
    """
    if depth < 1 or depth > MAX_RELATION_DEPTH:
        raise ValueError("depth out of range: %r" % (depth,))
    by_id = {r["record_id"]: r for r in index["records"]}
    if record_id not in by_id:
        return [], 0
    adj = base.adjacency()
    found = {}  # record_id -> annotation (first, i.e. shortest, path wins)
    frontier = [(record_id, [record_id])]
    visited = {record_id}
    for _ in range(depth):
        next_frontier = []
        for node_id, path in frontier:
            for direction, other_id, rtype, basis in adj.get(node_id, []):
                if other_id in visited:
                    continue
                target = by_id.get(other_id)
                if target is None or target["state"] == "MISSING":
                    continue
                visited.add(other_id)
                found[other_id] = {
                    "type": rtype,
                    "direction": direction,
                    "basis": basis,
                    "path": path + [other_id],
                }
                next_frontier.append((other_id, path + [other_id]))
        frontier = next_frontier
        if not frontier:
            break
    ordered = sorted(found.items(),
                     key=lambda kv: (kv[1]["type"], kv[0]))
    entries = []
    for other_id, note in ordered[:MAX_RELATED_RETURNED]:
        view, _cut = return_record(by_id[other_id])
        view["relation"] = note
        entries.append(view)
    return entries, len(ordered)
