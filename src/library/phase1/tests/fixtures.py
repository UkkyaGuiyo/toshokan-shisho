"""Synthetic fixtures for Phase 1 tests. All data is invented here;
no real user data is read or used anywhere in this suite."""
import copy
import hashlib
import sys
from pathlib import Path

PHASE1 = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PHASE1))

FAKE_SHA = hashlib.sha256(b"synthetic body").hexdigest()
FAKE_SHA2 = hashlib.sha256(b"synthetic parent body").hexdigest()
TZ_TIME = "2030-01-04T11:00:00+09:00"
VALID_ULID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"


def classification(axes=None):
    if axes is None:
        axes = {
            "domain": {
                "axis_id": "domain", "node_id": "operations",
                "parent_node_id": "record",
                "taxonomy_version": "tax-1",
                "classification_status": "CLASSIFIED",
                "rule_id": "SYNTH-CLS-001",
                "provenance": "synthetic seed rule",
            },
            "owner": {
                "axis_id": "owner", "node_id": None,
                "parent_node_id": None,
                "taxonomy_version": "tax-1",
                "classification_status": "UNCLASSIFIED",
                "rule_id": None,
                "provenance": "not yet classified (partial)",
            },
        }
    return {"axes": axes}


def base_record(rid="synthetic:record-1"):
    return {
        "record_id": rid,
        "source": {"system": "synthetic", "resource_id": "syn-1",
                   "locator": "syn://records/1"},
        "search": {"title": "Synthetic Record One", "aliases": ["syn1"]},
        "state": "ACTIVE",
        "classification": classification(),
    }


def record_a_none(rid="synthetic:a-none"):
    r = base_record(rid)
    r["canonicality"] = "A"
    r["body"] = {"mode": "none",
                 "source_locator": "https://example.invalid/doc/1"}
    return r


def record_a_in_place(rid="synthetic:a-inplace"):
    r = base_record(rid)
    r["canonicality"] = "A"
    r["source_kind"] = "runtime_managed_reference"
    r["body"] = {"mode": "in_place", "locator": "/synthetic/live/file.md"}
    return r


def record_b_stored(rid="synthetic:b-stored"):
    r = base_record(rid)
    r["canonicality"] = "B"
    r["body"] = {"mode": "stored",
                 "store_locator": "store://synthetic/1",
                 "sha256_at_storage": FAKE_SHA,
                 "revision": 1,
                 "stored_at": TZ_TIME}
    return r


def record_b_in_place(rid="synthetic:b-inplace"):
    r = base_record(rid)
    r["canonicality"] = "B"
    r["body"] = {"mode": "in_place",
                 "locator": "/synthetic/live/person.md",
                 "sha256_last_checked": FAKE_SHA,
                 "sha256_last_checked_at": TZ_TIME}
    return r


def partial_stored(ulid=VALID_ULID, parent_id="synthetic:b-stored"):
    return {
        "partial_record_id": ulid,
        "kind": "failure_record",
        "parent_record_id": parent_id,
        "parent_revision": {"form": "stored", "revision": 1},
        "source_range": {"type": "byte_range", "start": 10, "end": 42},
        "taxonomy_version": "tax-1",
        "provenance": "synthetic annotation",
    }


def partial_in_place(ulid=VALID_ULID, parent_id="synthetic:b-inplace"):
    return {
        "partial_record_id": ulid,
        "kind": "failure_record",
        "parent_record_id": parent_id,
        "parent_revision": {"form": "in_place", "sha256": FAKE_SHA2,
                            "checked_at": TZ_TIME},
        "source_range": {"type": "line_range", "start_line": 3,
                         "end_line": 9},
        "taxonomy_version": "tax-1",
        "provenance": "synthetic annotation",
    }


def index_v2(records):
    return {"schema_version": "4.0-g1", "snapshot_at": TZ_TIME,
            "records": records}


def legacy_record(rid="synthetic:legacy-1"):
    return {
        "record_id": rid,
        "source": {"system": "synthetic", "resource_id": "leg-1",
                   "locator": "syn://legacy/1"},
        "search": {"title": "Legacy Record", "aliases": []},
        "state": "ACTIVE",
        "classification": {"owner_id": "operator",
                           "domain_id": "operations",
                           "asset_kind": "mechanism",
                           "rule_id": "L1-CLS-001"},
        "classification_error": None,
        "indexed_at": "2030-01-02T00:00:00+00:00",
        "missing_checks": 0,
    }


def legacy_index():
    return {"schema_version": "1.0-g1",
            "snapshot_at": "2030-01-02T00:00:00+00:00",
            "source_mode": "synthetic",
            "records": [legacy_record(),
                        legacy_record("synthetic:legacy-2")]}


def clone(obj):
    return copy.deepcopy(obj)
