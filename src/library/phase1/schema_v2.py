"""Schema 4.0-g1 validator for the librarian catalog index.

Phase 1 deliverable (design-review, section 8 items 1-4, 7-9).
This is the G2 validator extended to the new schema: a single entry
point (validate_index) dispatches on schema_version --

  * "4.0-g1"  -> full validation under the frozen design v1.7.4
                 (sections 3.2 / 3.3) and decisions D1-D5.
  * "1.0-g1"  -> identified as LEGACY. Structural identification only;
                 the data is never converted and never accepted as
                 4.0-g1 (D1 implementation conditions 3-4).
  * "2.0-g1" and "3.0-g1" -> SUPERSEDED by 4.0-g1. Not accepted as
                 the current kind: classify_schema returns kind
                 "unknown" with a problem identifying the version as
                 superseded, and the data is never silently converted
                 (D1 discipline, in parallel to the 1.0-g1 treatment).
  * anything else, or a missing schema_version -> Fail Closed.

validate_index returns a list of problems; an empty list means valid
*for the identified schema kind*. Callers must check the returned
``schema_kind``: a legacy index is "valid legacy", never "valid v2".

Fail Closed throughout: every structural surprise is a problem entry,
never a silent pass, never an exception escaping to the caller.

F019-01 hardening: every layer type-checks its input BEFORE
descending into it, so no JSON-representable value -- of any type, at
any position -- can make a check raise. Invalid values are never used
as set members or dict keys, and problem messages are formatted only
from type-safe descriptions (never by sorting raw, possibly
mixed-type, keys). This is per-layer checking, not a blanket
try/except: each surprise becomes a specific problem entry.

F019-02 hardening: every object level carries an explicit field
allowlist (see the *_FIELDS constants); a field outside the list is a
problem. The body allowlist is per body.mode, so a body text smuggled
under an invented field name is rejected like any other surprise.

F020-02 hardening: known fields also carry TYPE constraints (see
TYPE_TABLE). "Absent" and "null" are different states for optional
fields: an optional field that is present must satisfy its type --
null is rejected unless the type itself admits null. ID / locator /
classification-name strings must contain non-whitespace content.

F020-05: schema_v2.json is a real JSON Schema (draft 2020-12) for
the structural subset of this contract, and TYPE_TABLE below is its
Python-side mirror. The definition-diff test
(tests/test_f020_regressions.py) mechanically compares the two:
field sets per level and the per-field type token ("x-py-type" in
the JSON, TYPE_TABLE here). Constraints JSON Schema cannot express
(cross-field and cross-record rules) are declared in the JSON file
under "x-custom-constraints" and are enforced ONLY here -- this
validator remains the normative implementation.

Access revision v3 (owner decision; design-review,
items C03/C06/C17): the record level carries
an optional "access" field with the ACCESS_POLICY
reference-permission classification inside the record (light spec
the access light spec v3, section 3.1; the overlay
alternative was rejected by the owner). Its conditional rules --
purposes required iff the category is 目的限定 and forbidden
otherwise; the explicit-permission record permitted only for
明示許可 -- are cross-field constraints, declared in
schema_v2.json under "x-custom-constraints" (CC-9) and enforced
here in validate_access. C06 tightening (v2, retained): inside
explicit_permission, granted_by must be exactly "owner" (closed
set {owner}), and purposes is REQUIRED there -- a non-empty,
duplicate-free list whose every element is in ACCESS_PURPOSE_IDS.
C06 residual (v3): explicit_permission, when present, must
also carry a complete "decision_reference" object tying the
permission to the owner's direct decision (decision_id /
target_record_id / purposes / granted_at / source). The schema
does NOT prove the owner's utterance; the reference makes the
permission traceable to a recorded decision (a design-review
condition, maintained -- light spec v3 section 3.1.2). The primary
version constant is now SCHEMA_CURRENT; SCHEMA_V2 is kept as a
compatibility alias with the identical value (design-review C03
residual).

Version revision record (v2 revision, superseding the v1 revision
note which kept the identifier unchanged): the schema_version
identifier is BUMPED to "3.0-g1". Canon: the implementation plan,
section 4, decision D1 (confirmed by the external reviewer in
Phase 0) -- the
identifier is <major>.<minor>-g<generation>; the "-g1" suffix is
the G2-line generation notation, carried over unchanged; and a
change that the previous version's readers cannot silently read
requires a MAJOR bump. Frozen design v1.7.4 section 3.3: never
silently add fields to the current schema version; issue a new
version. Empirical basis: the 2.0-g1 validator rejects catalogs
carrying "access" with 426 unknown-field problems (proven in the
v1 revision round), so old (2.0-g1) readers cannot silently read
revised data -- hence major 2 -> 3, minor reset to 0, generation
suffix "-g1" retained: "3.0-g1". An absent access field remains
valid (UNDETERMINED semantics, light spec v3 3.1). The v3
tightening above does NOT change the identifier: decision_reference
lives inside the already-introduced access field, no record written
under the v2 revision carries an explicit_permission object (the
current classification proposal contains no 明示許可 records), and
3.0-g1 was never reflected into production -- see
the v3 revision report for the full reasoning.

Gate amendment (pre-submission red-team gate finding
G3-01, closing that gate's OBS-1 mechanically): validate_access now
rejects "public_distribution" inside a 目的限定 record's purposes.
Public distribution is reachable only via the category 公開可,
which carries no purposes; light spec v3 section 3.2 states the
same affirmative rule (dated revision note there). The JSON mirror
expresses the rule as an additional if/then clause in $defs/access,
and CC-9 records it. The identifier stays "3.0-g1" by the same
reasoning as the v3 tightening: the rule only rejects data the
classification proposal never legitimately contained (the single
candidate that did contain it was caught by the gate before any
submission and rebuilt), and no catalog stamped 3.0-g1 has been
issued or reflected anywhere.

Fix round 4 (design-review):
C22 -- the G3-01 closure covered only the 目的限定 route; the
explicit_permission route still admitted "public_distribution" in
its purposes (her probe record was accepted by both validators).
validate_access now rejects "public_distribution" inside
explicit_permission.purposes AND inside decision_reference.purposes
(the reference must equal the permission's purposes, so the bypass
is closed on both sides). Distribution is reachable ONLY via the
category 公開可. The JSON mirror narrows the purposes enum of
$defs/explicit_permission and $defs/decision_reference to the five
non-distribution purpose ids. C06 -- decision_reference.decision_id
must now carry the resolvable reference FORMAT defined in light
spec v3 section 3.1.2 (fix-round revision note): "<store>:<locator>"
with store one of review / state / note / log, naming the existing
decision-record stores (the design-review decision ledger, the
operations state file, the operator's notes file, the daily logs).
The schema enforces the
FORMAT only; it does not and cannot check that the referenced
decision exists -- existence is established by the human collation
procedure in the spec and, in tests, by an existence check against
a fixture decision store.
Her made-up-id probe ("made-up-nonexistent-decision") fails the
format check; a well-formed but nonexistent reference passes the
schema and is caught by collation -- that limit is stated, not
hidden. The identifier stays "3.0-g1": both changes only reject
data that no issued or proposed catalog legitimately contains (the
current classification proposal contains zero 明示許可 records),
and 3.0-g1 has never been reflected into production.

Checkpoint revision (checkpoint gate (4) reflection;
design v1.7, the taxonomy revision, and the schema revision with
field contract rev3, each accepted at design-review): adds the
optional top-level "checkpoint" object (checkpoint chains, gates,
conditions, judgment history) under the field contract rev3. A
record without any checkpoint marker is unchanged (contract form
(a)); a record carrying any marker (record_kind node "checkpoint",
a checkpoint_role axis entry, or the checkpoint field itself, null
included) must satisfy validate_checkpoint in full (form (b)).
Empirical basis for the major bump: the 3.0-g1 validator rejects
records carrying "checkpoint" as an unknown field, so old (3.0-g1)
readers cannot silently read revised data -- hence major 3 -> 4,
minor reset to 0, generation suffix "-g1" retained: "4.0-g1".
The contract's CC-9..CC-15 are declared in schema_v2.json as
CC-10..CC-16 (production CC-9 is the access constraint); the rule
order and content are unchanged.
"""
import re
from datetime import datetime

SCHEMA_CURRENT = "4.0-g1"
# Compatibility alias (design-review C03 residual): existing callers and
# tests import SCHEMA_V2; it is the SAME value as SCHEMA_CURRENT,
# not a separate version.
SCHEMA_V2 = SCHEMA_CURRENT
SCHEMA_LEGACY = "1.0-g1"
SCHEMA_SUPERSEDED = ("2.0-g1", "3.0-g1")

VALID_STATES = ("ACTIVE", "MISSING", "STALE")
BODY_MODES = ("none", "stored", "in_place")
# Access classification (light spec 3.1): the five ACCESS_POLICY
# reference-permission categories, used verbatim -- no new category
# is invented here -- and the closed purpose-id enumeration of the
# owner-approved light purpose_map (light spec section 2, approved
# by the owner).
ACCESS_CATEGORIES = ("通常参照", "目的限定", "明示許可", "禁止",
                     "公開可")
ACCESS_PURPOSE_IDS = ("owner_decision", "ai_report", "audit_review",
                      "external_text", "system_operation",
                      "public_distribution")
# R010-05 allowed combinations: (canonicality, body.mode)
ALLOWED_COMBINATIONS = {
    ("A", "none"), ("A", "in_place"),
    ("B", "stored"), ("B", "in_place"),
}
SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
ULID_RE = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")
# C06 (fix round 4): decision_reference.decision_id must be a
# resolvable reference into one of the EXISTING decision-record
# stores -- "<store>:<locator>", store in DECISION_ID_STORES:
#   review: the design-review decision ledger (locator = the
#           review identifier)
#   state:  the operations state file
#           (locator = "<stage_id>@<YYYY-MM-DD HH:MM>")
#   note:   the operator's notes file (locator = the entry heading)
#   log:    the daily logs (locator = "<date>@<anchor>")
# The schema enforces this FORMAT only; existence is checked by the
# human collation procedure (light spec v3 section 3.1.2), never by
# this validator.
# C29 (fix round 5): the format is now a FULL match against
# each store's documented locator shape. The round-4 pattern
# anchored only the start ("^(evp|state|memory|daily):\S"), so
# "evp:x trailing-junk" passed both validators (her probe). The
# per-store shapes below are exactly the locator forms documented
# in light spec v3 section 3.1.2: a review identifier for review
# (an optional -R / -REPLY style suffix is tolerated),
# "<stage>@<date> <time>" for state (the space inside the timestamp
# is part of the documented shape), a non-blank heading with no
# leading/trailing whitespace for note, and "<date>@<anchor>" for
# log.
DECISION_ID_STORES = ("review", "state", "note", "log")
DECISION_ID_RE = re.compile(
    r"^(?:"
    r"review:REV/1-[0-9]+-[0-9]+(?:-[A-Z]+)?"
    r"|state:[A-Za-z0-9_.\-]+@[0-9]{4}-[0-9]{2}-[0-9]{2}"
    r" [0-9]{2}:[0-9]{2}"
    r"|note:\S(?:.*\S)?"
    r"|log:[0-9]{4}-[0-9]{2}-[0-9]{2}@\S(?:.*\S)?"
    r")$")

# ------------------------------------------------------- F019-02 ----
# Field allowlists. A field outside the list for its level is a
# validation problem. Mirrored in schema_v2.json.
ENVELOPE_FIELDS = {"schema_version", "snapshot_at", "records"}
RECORD_FIELDS = {"record_id", "source", "search", "state",
                 "canonicality", "source_kind", "body",
                 "classification", "partial_records", "access",
                 "checkpoint"}
ACCESS_FIELDS = {"category", "purposes", "explicit_permission"}
EXPLICIT_PERMISSION_FIELDS = {"granted_by", "recorded_at",
                              "scope_note", "purposes",
                              "decision_reference"}
# C06 residual: the decision-record reference inside
# explicit_permission. All five fields are required when the
# reference is present; the reference itself is required whenever
# explicit_permission is present (completeness rule above).
DECISION_REFERENCE_FIELDS = {"decision_id", "target_record_id",
                             "purposes", "granted_at", "source"}
SOURCE_FIELDS = {"system", "locator", "resource_id", "branch",
                 "path", "revision"}
SEARCH_FIELDS = {"title", "aliases"}
CLASSIFICATION_FIELDS = {"axes"}
AXIS_ENTRY_FIELDS = {"axis_id", "node_id", "parent_node_id",
                     "taxonomy_version", "classification_status",
                     "rule_id", "provenance"}
PARTIAL_RECORD_FIELDS = {"partial_record_id", "kind",
                         "parent_record_id", "parent_revision",
                         "source_range", "taxonomy_version",
                         "provenance"}
BODY_FIELDS_BY_MODE = {
    "none": {"mode", "source_locator"},
    "stored": {"mode", "store_locator", "sha256_at_storage",
               "revision", "stored_at"},
    "in_place": {"mode", "locator", "sha256_last_checked",
                 "sha256_last_checked_at"},
}
SOURCE_RANGE_FIELDS_BY_TYPE = {
    "byte_range": {"type", "start", "end", "display"},
    "line_range": {"type", "start_line", "end_line"},
    "heading_anchor": {"type", "heading_path", "occurrence"},
    "time_range": {"type", "start", "end"},
    "message_range": {"type", "message_ids", "turn_start", "turn_end"},
}

# ------------------------------------------------------- F020-05 ----
# Declared field/type table: the Python-side mirror of
# schema_v2.json. Every field of every level, with its type token.
# The definition-diff test compares this table against the JSON
# Schema mechanically (field sets + "x-py-type" tokens); the
# validators below implement exactly these types (F020-02).
#
# Token vocabulary:
#   string / nonblank-string        str (nonblank: strip() non-empty)
#   string-or-null                  str or None
#   nonblank-string-or-null         str (nonblank) or None
#   iso8601-with-tz                 str, ISO 8601, timezone required
#   sha256-hex                      64 hex characters
#   ulid                            D3 ULID surface form
#   positive-int / nonnegative-int  int (never bool)
#   array / object / enum           JSON array / object / closed set
#   array-of-string                 list of str
#   array-of-nonblank-string       non-empty list of nonblank str
#   provenance                      nonblank str, or non-empty
#                                   object/array (F019-03C)
#   iso8601-with-tz-or-null         iso8601-with-tz or None
#                                   (checkpoint revision, contract
#                                   rev3 section 9)
#   positive-int-or-null            positive-int or None
#   nonnegative-int-or-null         nonnegative-int or None
#   integer-or-null                 int (never bool) or None
#   enum-or-null                    the field's enum value or None
#   object-or-null                  the defined object or None; the
#                                   object form is fully validated
TYPE_TABLE = {
    "envelope": {
        "schema_version": "string",
        "snapshot_at": "iso8601-with-tz",
        "records": "array",
    },
    "record": {
        "record_id": "nonblank-string",
        "source": "object",
        "search": "object",
        "state": "enum",
        "canonicality": "enum",
        "source_kind": "string",
        "body": "object",
        "classification": "object",
        "partial_records": "array",
        "access": "object",
        "checkpoint": "object",
    },
    "checkpoint": {
        "due_at": "iso8601-with-tz-or-null",
        "planned_at": "iso8601-with-tz-or-null",
        "lead_days": "nonnegative-int-or-null",
        "lifecycle": "enum",
        "notify_version": "positive-int",
        "overdue_version": "positive-int-or-null",
        "chain_id": "nonblank-string",
        "successor_record_id": "nonblank-string-or-null",
        "chain_root_record_id": "nonblank-string",
        "gate": "object-or-null",
    },
    "checkpoint.gate": {
        "start_trigger": "object",
        "observation_start_planned_at": "iso8601-with-tz-or-null",
        "observation_started_at": "iso8601-with-tz-or-null",
        "conditions_version": "positive-int",
        "judgments": "array",
        "observation_period_days": "nonnegative-int",
        "earliest_judgment_at": "iso8601-with-tz-or-null",
        "conditions": "array",
    },
    "checkpoint.condition": {
        "condition_id": "nonblank-string",
        "kind": "enum",
        "metric": "nonblank-string-or-null",
        "comparator": "enum-or-null",
        "value": "integer-or-null",
        "window": "enum-or-null",
        "subject_record_id": "nonblank-string-or-null",
        "trigger_relation": "enum-or-null",
        "source": "object-or-null",
    },
    "checkpoint.judgment": {
        "judged_at": "iso8601-with-tz",
        "judge": "enum",
        "outcome": "enum",
        "note_ref": "nonblank-string",
        "conditions_version": "positive-int",
    },
    "checkpoint.start_trigger.fixed": {
        "type": "enum",
        "at": "iso8601-with-tz",
    },
    "checkpoint.start_trigger.predecessor_completion": {
        "type": "enum",
        "predecessor_record_id": "nonblank-string",
    },
    "checkpoint.source": {
        "locator": "nonblank-string",
        "note": "string-or-null",
    },
    "source": {
        "system": "nonblank-string",
        "locator": "nonblank-string",
        "resource_id": "string",
        "branch": "string",
        "path": "string-or-null",
        "revision": "string",
    },
    "search": {
        "title": "nonblank-string",
        "aliases": "array-of-string",
    },
    "classification": {
        "axes": "object",
    },
    "axis_entry": {
        "axis_id": "nonblank-string",
        "node_id": "nonblank-string-or-null",
        "parent_node_id": "nonblank-string-or-null",
        "taxonomy_version": "nonblank-string",
        "classification_status": "enum",
        "rule_id": "nonblank-string-or-null",
        "provenance": "provenance",
    },
    "partial_record": {
        "partial_record_id": "ulid",
        "kind": "nonblank-string",
        "parent_record_id": "string",
        "parent_revision": "object",
        "source_range": "object",
        "taxonomy_version": "nonblank-string",
        "provenance": "provenance",
    },
    "body.none": {
        "mode": "enum",
        "source_locator": "nonblank-string",
    },
    "body.stored": {
        "mode": "enum",
        "store_locator": "nonblank-string",
        "sha256_at_storage": "sha256-hex",
        "revision": "positive-int",
        "stored_at": "iso8601-with-tz",
    },
    "body.in_place": {
        "mode": "enum",
        "locator": "nonblank-string",
        "sha256_last_checked": "sha256-hex",
        "sha256_last_checked_at": "iso8601-with-tz",
    },
    "parent_revision.stored": {
        "form": "enum",
        "revision": "positive-int",
    },
    "parent_revision.in_place": {
        "form": "enum",
        "sha256": "sha256-hex",
        "checked_at": "iso8601-with-tz",
    },
    "source_range.byte_range": {
        "type": "enum",
        "start": "nonnegative-int",
        "end": "positive-int",
        "display": "object",
    },
    "source_range.line_range": {
        "type": "enum",
        "start_line": "positive-int",
        "end_line": "positive-int",
    },
    "source_range.heading_anchor": {
        "type": "enum",
        "heading_path": "array-of-nonblank-string",
        "occurrence": "positive-int",
    },
    "source_range.time_range": {
        "type": "enum",
        "start": "iso8601-with-tz",
        "end": "iso8601-with-tz",
    },
    "source_range.message_range": {
        "type": "enum",
        "message_ids": "array-of-nonblank-string",
        "turn_start": "nonnegative-int",
        "turn_end": "nonnegative-int",
    },
}


# ------------------------------------------------------------ helpers --

def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _describe_keys(mapping):
    """Type-safe rendering of a dict's keys for problem messages.

    Raw keys are never sorted directly: a dict with mixed-type keys
    (e.g. {1: ..., "form": ...}) would make sorted() itself raise.
    Sorting the reprs (always strings) cannot raise (F019-01 req. 5).
    """
    return "{%s}" % ", ".join(sorted(repr(k) for k in mapping))


def _unknown_fields(mapping, allowed, where):
    """F019-02: one problem per field outside the allowlist."""
    return ["%s carries unknown field %r (not in the schema "
            "allowlist)" % (where, key)
            for key in mapping if key not in allowed]


def _parse_iso8601(value):
    """Parse an ISO 8601 string to an aware datetime, or None.

    Naive datetimes (no timezone) parse but are returned as None:
    every timestamp in this schema must carry a timezone (D2/D5).
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed


def _is_iso8601_with_tz(value):
    """ISO 8601 string carrying an explicit timezone (D2/D5 formats)."""
    return _parse_iso8601(value) is not None


def _is_nonempty_provenance(value):
    """Provenance: a non-blank string or a non-empty object/array.

    Numbers, booleans and None are not provenance (F019-03C);
    a whitespace-only string is not provenance either (F020-02).
    """
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (dict, list)):
        return bool(value)
    return False


def _is_nonblank_str(value):
    """F020-02: IDs, locators and classification names must carry
    non-whitespace content; a whitespace-only string is rejected."""
    return isinstance(value, str) and bool(value.strip())


def is_valid_ulid(value):
    """D3 surface check: 26 chars, Crockford base32, no 48-bit overflow."""
    if not isinstance(value, str) or not ULID_RE.match(value):
        return False
    return value[0] in "01234567"


# ---------------------------------------------------------------- D2 --

def validate_parent_revision(value):
    """D2 final form. Returns a list of problems (empty = valid).

    {"form":"stored","revision":<positive int>} or
    {"form":"in_place","sha256":<64 hex>,"checked_at":<ISO 8601 + tz>}.
    form is mandatory; the forms never mix fields; the form is never
    inferred from field presence.
    """
    problems = []
    if not isinstance(value, dict):
        return ["parent_revision is not an object"]
    form = value.get("form")
    if form is None:
        return ["parent_revision.form is missing (form is mandatory; "
                "it is never inferred from field presence)"]
    if form == "stored":
        if set(value) != {"form", "revision"}:
            problems.append(
                "parent_revision(stored) must carry exactly "
                "{form, revision}; got %s" % _describe_keys(value))
        revision = value.get("revision")
        if not _is_int(revision) or revision < 1:
            problems.append(
                "parent_revision(stored).revision must be a positive "
                "integer; got %r" % (revision,))
    elif form == "in_place":
        if set(value) != {"form", "sha256", "checked_at"}:
            problems.append(
                "parent_revision(in_place) must carry exactly "
                "{form, sha256, checked_at}; got %s"
                % _describe_keys(value))
        sha = value.get("sha256")
        if not isinstance(sha, str) or not SHA256_RE.match(sha):
            problems.append(
                "parent_revision(in_place).sha256 must be 64 hex "
                "characters; got %r" % (sha,))
        if not _is_iso8601_with_tz(value.get("checked_at")):
            problems.append(
                "parent_revision(in_place).checked_at must be ISO 8601 "
                "with timezone; got %r" % (value.get("checked_at"),))
    else:
        problems.append("parent_revision.form is unknown: %r" % (form,))
    return problems


# --------------------------------------------------------- source_range --

def validate_source_range(value):
    """R010-03 typed union; a free-text-only range is forbidden."""
    if isinstance(value, str) or not isinstance(value, dict):
        return ["source_range must be a typed object, not free text"]
    rtype = value.get("type")
    problems = []
    allowed = SOURCE_RANGE_FIELDS_BY_TYPE.get(rtype) \
        if isinstance(rtype, str) else None
    if allowed is not None:
        problems.extend(_unknown_fields(
            value, allowed, "source_range(%s)" % rtype))
    if rtype == "byte_range":
        start, end = value.get("start"), value.get("end")
        if not _is_int(start) or not _is_int(end) or \
                start < 0 or end < 1 or start >= end:
            problems.append(
                "source_range(byte_range) needs integer 0 <= start < "
                "end; got start=%r end=%r" % (start, end))
        # F020-02: auxiliary fields carry types too -- display, when
        # present, is an object (absent is fine; null is not).
        if "display" in value and not isinstance(value["display"], dict):
            problems.append(
                "source_range(byte_range).display must be an object; "
                "got %r" % (value["display"],))
    elif rtype == "line_range":
        start, end = value.get("start_line"), value.get("end_line")
        if not _is_int(start) or not _is_int(end) or \
                start < 1 or end < start:
            problems.append(
                "source_range(line_range) needs 1 <= start_line <= "
                "end_line; got %r..%r" % (start, end))
    elif rtype == "heading_anchor":
        path = value.get("heading_path")
        if not isinstance(path, list) or not path or \
                not all(_is_nonblank_str(h) for h in path):
            problems.append(
                "source_range(heading_anchor).heading_path must be a "
                "non-empty list of non-blank strings")
        occ = value.get("occurrence")
        if not _is_int(occ) or occ < 1:
            problems.append(
                "source_range(heading_anchor).occurrence must be a "
                "positive integer; got %r" % (occ,))
    elif rtype == "time_range":
        # F019-03D: compare parsed instants, never the raw strings --
        # string order disagrees with instant order across timezones.
        start = _parse_iso8601(value.get("start"))
        end = _parse_iso8601(value.get("end"))
        if start is None or end is None:
            problems.append(
                "source_range(time_range) needs ISO 8601 start/end "
                "with timezone")
        elif start > end:
            problems.append(
                "source_range(time_range) start is after end "
                "(compared as instants, timezones applied)")
    elif rtype == "message_range":
        # F019-03E: strict union -- exactly one representation.
        has_ids = "message_ids" in value
        has_turns = "turn_start" in value or "turn_end" in value
        if has_ids and has_turns:
            problems.append(
                "source_range(message_range) must use exactly one "
                "representation: message_ids XOR a turn range, not "
                "both")
        elif has_ids:
            ids = value.get("message_ids")
            if not isinstance(ids, list) or not ids or \
                    not all(_is_nonblank_str(m) for m in ids):
                problems.append(
                    "source_range(message_range).message_ids must be "
                    "a non-empty list of non-blank strings "
                    "(F020-02: empty/blank IDs are rejected)")
        elif has_turns:
            start, end = value.get("turn_start"), value.get("turn_end")
            if "turn_start" not in value or "turn_end" not in value:
                problems.append(
                    "source_range(message_range) turn range needs "
                    "both turn_start and turn_end")
            elif not _is_int(start) or not _is_int(end) or \
                    start < 0 or end < start:
                problems.append(
                    "source_range(message_range) needs turn_start <= "
                    "turn_end (both, >= 0)")
        else:
            problems.append(
                "source_range(message_range) needs message_ids or a "
                "turn range")
    else:
        problems.append("source_range.type is unknown: %r" % (rtype,))
    return problems


# -------------------------------------------------------- classification --

def validate_classification(value, where):
    """Hierarchical ladder form (frozen design 3.2). Partial OK."""
    problems = []
    if not isinstance(value, dict) or \
            not isinstance(value.get("axes"), dict):
        return ["%s.classification must be an object with an 'axes' "
                "object" % where]
    problems.extend(_unknown_fields(
        value, CLASSIFICATION_FIELDS, "%s.classification" % where))
    for axis_id, entry in value["axes"].items():
        at = "%s.classification.axes[%r]" % (where, axis_id)
        if not isinstance(axis_id, str):
            problems.append("%s: axis key is not a string" % at)
        if not isinstance(entry, dict):
            problems.append("%s is not an object" % at)
            continue
        problems.extend(_unknown_fields(entry, AXIS_ENTRY_FIELDS, at))
        for field in AXIS_ENTRY_FIELDS:
            if field not in entry:
                problems.append("%s lacks %s" % (at, field))
        if not _is_nonblank_str(entry.get("axis_id")):
            problems.append("%s.axis_id must be a non-blank string"
                            % at)
        elif entry.get("axis_id") != axis_id:
            problems.append("%s.axis_id does not match its key" % at)
        status = entry.get("classification_status")
        if status not in ("CLASSIFIED", "UNCLASSIFIED"):
            problems.append(
                "%s.classification_status is unknown: %r" % (at, status))
        if not _is_nonblank_str(entry.get("taxonomy_version")):
            problems.append("%s.taxonomy_version must be a non-blank "
                            "string" % at)
        # F020-02: rule_id carries its declared type under EVERY
        # status -- a non-string rule_id (e.g. 42) is rejected even
        # on an UNCLASSIFIED axis, where it is not otherwise used.
        rule_id = entry.get("rule_id")
        if rule_id is not None and not _is_nonblank_str(rule_id):
            problems.append("%s.rule_id must be a non-blank string "
                            "or null; got %r" % (at, rule_id))
        if status == "CLASSIFIED":
            if not _is_nonblank_str(entry.get("node_id")):
                problems.append("%s is CLASSIFIED but node_id is "
                                "missing" % at)
            if not _is_nonblank_str(rule_id):
                problems.append("%s is CLASSIFIED but rule_id is "
                                "missing" % at)
        if status == "UNCLASSIFIED":
            # F019-03B: an unclassified axis sits at no node at all;
            # both node_id and parent_node_id must be null.
            if entry.get("node_id") is not None:
                problems.append("%s is UNCLASSIFIED but carries a "
                                "node_id" % at)
            if entry.get("parent_node_id") is not None:
                problems.append("%s is UNCLASSIFIED but carries a "
                                "parent_node_id" % at)
        if entry.get("node_id") is not None and \
                not _is_nonblank_str(entry.get("node_id")):
            problems.append("%s.node_id must be a non-blank string "
                            "or null" % at)
        if entry.get("parent_node_id") is not None and \
                not _is_nonblank_str(entry.get("parent_node_id")):
            problems.append("%s.parent_node_id must be a non-blank "
                            "string or null" % at)
        if not _is_nonempty_provenance(entry.get("provenance")):
            problems.append("%s.provenance is missing/empty or of an "
                            "invalid type" % at)
    return problems


# --------------------------------------------------------------- access --

def validate_access(value, where, record_id=None):
    """Access classification (light spec v3 3.1, CC-9).

    The field is OPTIONAL at the record level: an absent access
    field is valid and means UNDETERMINED -- the record is excluded
    from the access projection, and no default is ever filled in.
    A PRESENT field must be fully well-formed: present-but-null,
    like every other optional field in this schema, is a type
    violation, not an absence (F020-02).

    Shape:

      {"category": one of ACCESS_CATEGORIES,
       "purposes": [...]            -- required iff the category is
                                      目的限定, forbidden otherwise;
                                      a non-empty, duplicate-free
                                      subset of ACCESS_PURPOSE_IDS,
                                      and must NOT contain
                                      "public_distribution": public
                                      distribution is reachable only
                                      via the category 公開可, which
                                      carries no purposes (gate
                                      finding G3-01),
       "explicit_permission": {...} -- permitted only when the
                                      category is 明示許可; when
                                      present it must be complete
                                      (granted_by / recorded_at /
                                      scope_note / purposes /
                                      decision_reference).
                                      granted_by must be exactly
                                      "owner" (closed set {owner},
                                      C06); purposes is REQUIRED
                                      inside explicit_permission and
                                      must be a non-empty,
                                      duplicate-free list whose
                                      every element is in
                                      ACCESS_PURPOSE_IDS (C06), and
                                      must NOT contain
                                      "public_distribution":
                                      distribution is reachable
                                      only via the category 公開可
                                      (C22 -- the same rule
                                      G3-01 applied to 目的限定,
                                      now closed on the
                                      explicit-permission route too).
                                      decision_reference is REQUIRED
                                      whenever explicit_permission is
                                      present (C06 residual):
                                      an object with decision_id /
                                      target_record_id / purposes /
                                      granted_at / source, tying the
                                      permission to the owner's
                                      direct decision. Its purposes
                                      are bound by the same
                                      no-public_distribution rule.
                                      decision_id must carry the
                                      resolvable reference format
                                      "<store>:<locator>" (stores:
                                      evp / state / memory / daily;
                                      C06), as a FULL match
                                      against the store's locator
                                      shape (C29) -- the schema
                                      enforces the FORMAT only and
                                      does NOT check that the
                                      referenced decision exists;
                                      existence is established by
                                      the collation procedure
                                      (light spec v3 3.1.2). When
                                      the caller supplies the
                                      containing record's id
                                      (record_id), the reference's
                                      target_record_id must equal it
                                      and its purposes must equal
                                      the permission's purposes. The
                                      schema does NOT prove the
                                      owner's utterance; the
                                      reference makes the permission
                                      traceable (design-review condition).

    The ABSENCE of explicit_permission on a 明示許可 record is NOT
    a schema problem: light spec 3.2 assigns that state to the
    determination layer as UNDETERMINED -- a permission is never
    filled in by inference, and the schema layer does not
    pre-empt the determination layer's three-valued outcome.
    """
    problems = []
    if not isinstance(value, dict):
        return ["%s.access is not an object" % where]
    problems.extend(_unknown_fields(value, ACCESS_FIELDS,
                                    "%s.access" % where))
    category = value.get("category")
    if "category" not in value:
        problems.append("%s.access.category is missing (one of "
                        "the five ACCESS_POLICY categories is "
                        "required)" % where)
    elif category not in ACCESS_CATEGORIES:
        problems.append("%s.access.category is unknown: %r"
                        % (where, category))
    if "purposes" in value:
        purposes = value["purposes"]
        if category in ACCESS_CATEGORIES and category != "目的限定":
            problems.append(
                "%s.access.purposes is only permitted when the "
                "category is 目的限定; got category %r"
                % (where, category))
        if not isinstance(purposes, list):
            problems.append("%s.access.purposes must be an array; "
                            "got %r" % (where, purposes))
        else:
            if not purposes:
                problems.append("%s.access.purposes must not be "
                                "empty" % where)
            seen = set()
            for pid in purposes:
                if not isinstance(pid, str):
                    problems.append(
                        "%s.access.purposes carries a non-string "
                        "purpose id: %r" % (where, pid))
                elif pid not in ACCESS_PURPOSE_IDS:
                    problems.append(
                        "%s.access.purposes carries an unknown "
                        "purpose id: %r (not in the approved "
                        "purpose_map)" % (where, pid))
                elif pid == "public_distribution" and \
                        category == "目的限定":
                    problems.append(
                        "%s.access.purposes must not carry "
                        "'public_distribution' on a 目的限定 "
                        "record: public distribution is reachable "
                        "only via the category 公開可, which "
                        "carries no purposes (light spec v3 3.2; "
                        "gate finding G3-01)" % where)
                elif pid in seen:
                    problems.append(
                        "%s.access.purposes carries a duplicate "
                        "purpose id: %r" % (where, pid))
                else:
                    seen.add(pid)
    elif category == "目的限定":
        problems.append("%s.access with category 目的限定 requires "
                        "purposes" % where)
    if "explicit_permission" in value:
        permission = value["explicit_permission"]
        if category in ACCESS_CATEGORIES and category != "明示許可":
            problems.append(
                "%s.access.explicit_permission is only permitted "
                "when the category is 明示許可; got category %r"
                % (where, category))
        if not isinstance(permission, dict):
            problems.append("%s.access.explicit_permission is not "
                            "an object" % where)
        else:
            problems.extend(_unknown_fields(
                permission, EXPLICIT_PERMISSION_FIELDS,
                "%s.access.explicit_permission" % where))
            for field in EXPLICIT_PERMISSION_FIELDS:
                if field not in permission:
                    problems.append(
                        "%s.access.explicit_permission lacks %s"
                        % (where, field))
            if "granted_by" in permission and \
                    permission["granted_by"] != "owner":
                problems.append(
                    "%s.access.explicit_permission.granted_by "
                    "must be exactly 'owner' (closed set {owner}, "
                    "C06); got %r"
                    % (where, permission["granted_by"]))
            if "recorded_at" in permission and \
                    not _is_iso8601_with_tz(permission["recorded_at"]):
                problems.append(
                    "%s.access.explicit_permission.recorded_at "
                    "must be ISO 8601 with timezone; got %r"
                    % (where, permission["recorded_at"]))
            if "scope_note" in permission and \
                    not _is_nonblank_str(permission["scope_note"]):
                problems.append(
                    "%s.access.explicit_permission.scope_note "
                    "must be a non-blank string" % where)
            if "purposes" in permission:
                ep_purposes = permission["purposes"]
                if not isinstance(ep_purposes, list):
                    problems.append(
                        "%s.access.explicit_permission.purposes "
                        "must be an array; got %r"
                        % (where, ep_purposes))
                else:
                    if not ep_purposes:
                        problems.append(
                            "%s.access.explicit_permission.purposes "
                            "must not be empty" % where)
                    seen_ep = set()
                    for pid in ep_purposes:
                        if not isinstance(pid, str):
                            problems.append(
                                "%s.access.explicit_permission."
                                "purposes carries a non-string "
                                "purpose id: %r" % (where, pid))
                        elif pid not in ACCESS_PURPOSE_IDS:
                            problems.append(
                                "%s.access.explicit_permission."
                                "purposes carries an unknown "
                                "purpose id: %r (not in the approved "
                                "purpose_map)" % (where, pid))
                        elif pid == "public_distribution":
                            problems.append(
                                "%s.access.explicit_permission."
                                "purposes must not carry "
                                "'public_distribution': public "
                                "distribution is reachable only via "
                                "the category 公開可, which carries "
                                "no purposes (light spec v3 3.2; "
                                "C22, design-review)"
                                % where)
                        elif pid in seen_ep:
                            problems.append(
                                "%s.access.explicit_permission."
                                "purposes carries a duplicate "
                                "purpose id: %r" % (where, pid))
                        else:
                            seen_ep.add(pid)
            if "decision_reference" in permission:
                reference = permission["decision_reference"]
                if not isinstance(reference, dict):
                    problems.append(
                        "%s.access.explicit_permission."
                        "decision_reference is not an object" % where)
                else:
                    problems.extend(_unknown_fields(
                        reference, DECISION_REFERENCE_FIELDS,
                        "%s.access.explicit_permission."
                        "decision_reference" % where))
                    for field in DECISION_REFERENCE_FIELDS:
                        if field not in reference:
                            problems.append(
                                "%s.access.explicit_permission."
                                "decision_reference lacks %s"
                                % (where, field))
                    if "decision_id" in reference:
                        decision_id = reference["decision_id"]
                        if not _is_nonblank_str(decision_id):
                            problems.append(
                                "%s.access.explicit_permission."
                                "decision_reference.decision_id must "
                                "be a non-blank string" % where)
                        elif not DECISION_ID_RE.fullmatch(
                                decision_id):
                            # fullmatch, not match: the pattern's
                            # "$" anchor alone tolerates a trailing
                            # newline in Python ("...145\n" passed
                            # with match). Gate item G5-01,
                            # the check here must be a
                            # TRUE full match, as decision_reference
                            # and light_adapter already do. The
                            # shared pattern text keeps "^...$"
                            # because the same text serves the JSON
                            # Schema (ECMA has no \Z anchor).
                            problems.append(
                                "%s.access.explicit_permission."
                                "decision_reference.decision_id %r "
                                "is not a resolvable reference: it "
                                "must FULLY match the locator shape "
                                "of one of the stores evp / state / "
                                "memory / daily (the existing "
                                "decision-record stores; light spec "
                                "v3 3.1.2, C06; full match per "
                                "C29). The schema enforces "
                                "the format only; existence is "
                                "checked by the collation procedure, "
                                "not here"
                                % (where, decision_id))
                    if "source" in reference and \
                            not _is_nonblank_str(reference["source"]):
                        problems.append(
                            "%s.access.explicit_permission."
                            "decision_reference.source must be a "
                            "non-blank string" % where)
                    if "granted_at" in reference and \
                            not _is_iso8601_with_tz(
                                reference["granted_at"]):
                        problems.append(
                            "%s.access.explicit_permission."
                            "decision_reference.granted_at must "
                            "be ISO 8601 with timezone; got %r"
                            % (where, reference["granted_at"]))
                    if "target_record_id" in reference:
                        target = reference["target_record_id"]
                        if not _is_nonblank_str(target):
                            problems.append(
                                "%s.access.explicit_permission."
                                "decision_reference.target_record_id "
                                "must be a non-blank string" % where)
                        elif record_id is not None and \
                                target != record_id:
                            problems.append(
                                "%s.access.explicit_permission."
                                "decision_reference.target_record_id "
                                "%r does not match the containing "
                                "record %r" % (where, target, record_id))
                    if "purposes" in reference:
                        ref_purposes = reference["purposes"]
                        if not isinstance(ref_purposes, list):
                            problems.append(
                                "%s.access.explicit_permission."
                                "decision_reference.purposes must "
                                "be an array; got %r"
                                % (where, ref_purposes))
                        else:
                            if not ref_purposes:
                                problems.append(
                                    "%s.access.explicit_permission."
                                    "decision_reference.purposes "
                                    "must not be empty" % where)
                            seen_ref = set()
                            for pid in ref_purposes:
                                if not isinstance(pid, str):
                                    problems.append(
                                        "%s.access.explicit_"
                                        "permission.decision_"
                                        "reference.purposes carries "
                                        "a non-string purpose id: %r"
                                        % (where, pid))
                                elif pid not in ACCESS_PURPOSE_IDS:
                                    problems.append(
                                        "%s.access.explicit_"
                                        "permission.decision_"
                                        "reference.purposes carries "
                                        "an unknown purpose id: %r "
                                        "(not in the approved "
                                        "purpose_map)" % (where, pid))
                                elif pid == "public_distribution":
                                    problems.append(
                                        "%s.access.explicit_"
                                        "permission.decision_"
                                        "reference.purposes must "
                                        "not carry "
                                        "'public_distribution': "
                                        "public distribution is "
                                        "reachable only via the "
                                        "category 公開可 (C22, "
                                        "design-review)"
                                        % where)
                                elif pid in seen_ref:
                                    problems.append(
                                        "%s.access.explicit_"
                                        "permission.decision_"
                                        "reference.purposes carries "
                                        "a duplicate purpose id: %r"
                                        % (where, pid))
                                else:
                                    seen_ref.add(pid)
                            if isinstance(
                                    permission.get("purposes"), list) \
                                    and ref_purposes != \
                                    permission["purposes"]:
                                problems.append(
                                    "%s.access.explicit_permission."
                                    "decision_reference.purposes "
                                    "must equal the permission's "
                                    "purposes" % where)
    return problems


# ---------------------------------------------------------------- body --

# ------------------------------------------------ checkpoint ----
# Checkpoint validation (field contract rev3; CC-10..CC-16 in
# schema_v2.json, corresponding to the contract's CC-9..CC-15).
# validate_checkpoint is called for every record from
# validate_record_v2 and returns [] for marker-free records
# (contract form (a)); any marker makes the full contract
# apply (form (b), contract section 7.3).

CHECKPOINT_FIELDS = {"due_at","planned_at","lead_days","lifecycle","notify_version","overdue_version","chain_id","successor_record_id","chain_root_record_id","gate"}
CHECKPOINT_GATE_FIELDS = {"start_trigger","observation_start_planned_at","observation_started_at","conditions_version","judgments","observation_period_days","earliest_judgment_at","conditions"}
CHECKPOINT_CONDITION_FIELDS = {"condition_id","kind","metric","comparator","value","window","subject_record_id","trigger_relation","source"}
CHECKPOINT_JUDGMENT_FIELDS = {"judged_at","judge","outcome","note_ref","conditions_version"}
CHECKPOINT_TRIGGER_FIXED_FIELDS = {"type","at"}
CHECKPOINT_TRIGGER_PRED_FIELDS = {"type","predecessor_record_id"}
CHECKPOINT_CONDITION_SOURCE_FIELDS = {"locator","note"}

CHECKPOINT_LIFECYCLES = {"pending","completed","cancelled","occurred"}
CHECKPOINT_ROLES = {"goal","deadline","schedule","pre_stage","gate"}
CHECKPOINT_CONDITION_KINDS = {"observation_count","predecessor_completed","attestation"}
CHECKPOINT_COMPARATORS = {"eq","lte"}
CHECKPOINT_WINDOWS = {"fixed_from_start","rolling"}
CHECKPOINT_TRIGGER_RELATIONS = {"same","other"}
CHECKPOINT_JUDGES = {"operator", "reviewer"}
CHECKPOINT_JUDGMENT_OUTCOMES = {"passed","not_passed","deferred"}
CHECKPOINT_TRIGGER_TYPES = {"fixed","predecessor_completion"}

def _ck_is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)

def _ck_nonblank(v):
    return isinstance(v, str) and v.strip() != ""

def _ck_dt(v):
    return _parse_iso8601(v)

def validate_checkpoint(record, where):
    if not isinstance(record, dict):
        return []

    classification = record.get("classification")
    axes = classification.get("axes") if isinstance(classification, dict) else None

    kind_marker = False
    role_marker = False
    field_marker = "checkpoint" in record

    if isinstance(axes, dict):
        record_kind = axes.get("record_kind")
        if isinstance(record_kind, dict) and record_kind.get("node_id") == "checkpoint":
            kind_marker = True
        if "checkpoint_role" in axes:
            role_marker = True

    if not (kind_marker or role_marker or field_marker):
        return []

    problems = []

    # Kind requirement
    record_kind = axes.get("record_kind") if isinstance(axes, dict) else None
    if not (isinstance(record_kind, dict) and record_kind.get("classification_status") == "CLASSIFIED" and record_kind.get("node_id") == "checkpoint"):
        problems.append("%s.classification.axes.record_kind is invalid" % where)

    # Role requirement
    role = None
    checkpoint_role = axes.get("checkpoint_role") if isinstance(axes, dict) else None
    if isinstance(checkpoint_role, dict) and checkpoint_role.get("classification_status") == "CLASSIFIED" and checkpoint_role.get("node_id") in CHECKPOINT_ROLES:
        role = checkpoint_role.get("node_id")
        problems_role = False
    else:
        problems_role = True

    if problems_role:
        problems.append("%s.classification.axes.checkpoint_role is invalid" % where)

    # Field requirement
    if "checkpoint" not in record:
        problems.append("%s.checkpoint is missing" % where)
        ck = None
    else:
        ck = record.get("checkpoint")
        if ck is None:
            problems.append("%s.checkpoint must not be null" % where)
            ck = None
        elif not isinstance(ck, dict):
            problems.append("%s.checkpoint must be a dict" % where)
            return problems

    # Body / canonicality requirement
    body = record.get("body")
    if not (isinstance(body, dict) and body.get("mode") == "stored"):
        problems.append("%s.body is invalid" % where)
    if record.get("canonicality") != "B":
        problems.append("%s.canonicality is invalid" % where)

    if ck is not None:
        cwhere = where + ".checkpoint"
        problems.extend(_unknown_fields(ck, CHECKPOINT_FIELDS, cwhere))
        for f in CHECKPOINT_FIELDS:
            if f not in ck:
                problems.append("%s.%s is missing" % (cwhere, f))

        # due_at
        due_at_val = ck.get("due_at")
        due_at_dt = None
        if due_at_val is not None:
            due_at_dt = _ck_dt(due_at_val)
            if due_at_dt is None:
                problems.append("%s.due_at is invalid" % cwhere)

        # planned_at
        planned_at_val = ck.get("planned_at")
        planned_at_dt = None
        if planned_at_val is not None:
            planned_at_dt = _ck_dt(planned_at_val)
            if planned_at_dt is None:
                problems.append("%s.planned_at is invalid" % cwhere)

        # lead_days
        lead_days_val = ck.get("lead_days")
        if lead_days_val is not None:
            if not (_ck_is_int(lead_days_val) and lead_days_val >= 0):
                problems.append("%s.lead_days is invalid" % cwhere)

        # lifecycle
        lifecycle_val = ck.get("lifecycle")
        if lifecycle_val not in CHECKPOINT_LIFECYCLES:
            problems.append("%s.lifecycle is invalid" % cwhere)

        # notify_version
        notify_version_val = ck.get("notify_version")
        if not (_ck_is_int(notify_version_val) and notify_version_val >= 1):
            problems.append("%s.notify_version is invalid" % cwhere)

        # overdue_version
        overdue_version_val = ck.get("overdue_version")
        if overdue_version_val is not None:
            if not (_ck_is_int(overdue_version_val) and overdue_version_val >= 1):
                problems.append("%s.overdue_version is invalid" % cwhere)

        # chain_id
        chain_id_val = ck.get("chain_id")
        if not _ck_nonblank(chain_id_val):
            problems.append("%s.chain_id is invalid" % cwhere)

        # successor_record_id
        successor_record_id_val = ck.get("successor_record_id")
        if successor_record_id_val is not None and not _ck_nonblank(successor_record_id_val):
            problems.append("%s.successor_record_id is invalid" % cwhere)

        # chain_root_record_id
        chain_root_record_id_val = ck.get("chain_root_record_id")
        if not _ck_nonblank(chain_root_record_id_val):
            problems.append("%s.chain_root_record_id is invalid" % cwhere)

        # gate
        gate_val = ck.get("gate")
        if gate_val is not None:
            if not isinstance(gate_val, dict):
                problems.append("%s.gate must be a dict" % cwhere)
            else:
                problems.extend(_validate_checkpoint_gate(gate_val, cwhere + ".gate"))

        # Role table checks
        if role is not None:
            problems.extend(_validate_checkpoint_role_table(
                ck, role, cwhere))

    return problems

def _validate_checkpoint_judgment(j, where):
    problems = []
    if not isinstance(j, dict):
        return ["%s is not a dict" % where]

    for f in CHECKPOINT_JUDGMENT_FIELDS:
        if f not in j:
            problems.append("%s.%s is missing" % (where, f))

    problems.extend(_unknown_fields(j, CHECKPOINT_JUDGMENT_FIELDS, where))

    judged_at_val = j.get("judged_at")
    if _ck_dt(judged_at_val) is None:
        problems.append("%s.judged_at is invalid" % where)

    if j.get("judge") not in CHECKPOINT_JUDGES:
        problems.append("%s.judge is invalid" % where)

    if j.get("outcome") not in CHECKPOINT_JUDGMENT_OUTCOMES:
        problems.append("%s.outcome is invalid" % where)

    if not _ck_nonblank(j.get("note_ref")):
        problems.append("%s.note_ref is invalid" % where)

    cv = j.get("conditions_version")
    if not _ck_is_int(cv) or cv < 1:
        problems.append("%s.conditions_version is invalid" % where)

    return problems


def _validate_checkpoint_condition(cond, gate, where):
    problems = []
    if not isinstance(cond, dict):
        return ["%s is not a dict" % where]

    for f in CHECKPOINT_CONDITION_FIELDS:
        if f not in cond:
            problems.append("%s.%s is missing" % (where, f))

    problems.extend(_unknown_fields(cond, CHECKPOINT_CONDITION_FIELDS, where))

    if not _ck_nonblank(cond.get("condition_id")):
        problems.append("%s.condition_id is invalid" % where)

    kind = cond.get("kind")
    kind_valid = kind in CHECKPOINT_CONDITION_KINDS
    if not kind_valid:
        problems.append("%s.kind is invalid" % where)

    metric = cond.get("metric")
    comparator = cond.get("comparator")
    value = cond.get("value")
    window = cond.get("window")
    subject_record_id = cond.get("subject_record_id")
    trigger_relation = cond.get("trigger_relation")
    source = cond.get("source")

    if metric is not None and not _ck_nonblank(metric):
        problems.append("%s.metric is invalid" % where)
    if comparator is not None and comparator not in CHECKPOINT_COMPARATORS:
        problems.append("%s.comparator is invalid" % where)
    if value is not None and not _ck_is_int(value):
        problems.append("%s.value is invalid" % where)
    if window is not None and window not in CHECKPOINT_WINDOWS:
        problems.append("%s.window is invalid" % where)
    if subject_record_id is not None and not _ck_nonblank(subject_record_id):
        problems.append("%s.subject_record_id is invalid" % where)
    if trigger_relation is not None and trigger_relation not in CHECKPOINT_TRIGGER_RELATIONS:
        problems.append("%s.trigger_relation is invalid" % where)
    if source is not None and not isinstance(source, dict):
        problems.append("%s.source is invalid" % where)

    if kind_valid:
        if kind == "observation_count":
            if not _ck_nonblank(metric):
                problems.append("%s.metric is invalid" % where)
            if comparator not in CHECKPOINT_COMPARATORS:
                problems.append("%s.comparator is invalid" % where)
            if not _ck_is_int(value):
                problems.append("%s.value is invalid" % where)
            if window not in CHECKPOINT_WINDOWS:
                problems.append("%s.window is invalid" % where)
            if subject_record_id is not None:
                problems.append("%s.subject_record_id is invalid" % where)
            if trigger_relation is not None:
                problems.append("%s.trigger_relation is invalid" % where)
            if not isinstance(source, dict):
                problems.append("%s.source is invalid" % where)
            else:
                src_where = where + ".source"
                for sf in CHECKPOINT_CONDITION_SOURCE_FIELDS:
                    if sf not in source:
                        problems.append("%s.%s is missing" % (src_where, sf))
                problems.extend(_unknown_fields(source, CHECKPOINT_CONDITION_SOURCE_FIELDS, src_where))
                if not _ck_nonblank(source.get("locator")):
                    problems.append("%s.locator is invalid" % src_where)
                note_val = source.get("note")
                if note_val is not None and not isinstance(note_val, str):
                    problems.append("%s.note is invalid" % src_where)

        elif kind == "predecessor_completed":
            if not _ck_nonblank(subject_record_id):
                problems.append("%s.subject_record_id is invalid" % where)
            if trigger_relation not in CHECKPOINT_TRIGGER_RELATIONS:
                problems.append("%s.trigger_relation is invalid" % where)
            if metric is not None:
                problems.append("%s.metric is invalid" % where)
            if comparator is not None:
                problems.append("%s.comparator is invalid" % where)
            if value is not None:
                problems.append("%s.value is invalid" % where)
            if window is not None:
                problems.append("%s.window is invalid" % where)
            if source is not None:
                problems.append("%s.source is invalid" % where)

            if trigger_relation == "same":
                trig = gate.get("start_trigger") if isinstance(gate, dict) else None
                if not isinstance(trig, dict) or trig.get("type") != "predecessor_completion":
                    problems.append("%s.trigger_relation is invalid" % where)
                else:
                    if subject_record_id != trig.get("predecessor_record_id"):
                        problems.append("%s.subject_record_id is invalid" % where)

        elif kind == "attestation":
            if metric is not None:
                problems.append("%s.metric is invalid" % where)
            if comparator is not None:
                problems.append("%s.comparator is invalid" % where)
            if value is not None:
                problems.append("%s.value is invalid" % where)
            if window is not None:
                problems.append("%s.window is invalid" % where)
            if subject_record_id is not None:
                problems.append("%s.subject_record_id is invalid" % where)
            if trigger_relation is not None:
                problems.append("%s.trigger_relation is invalid" % where)
            if source is not None:
                problems.append("%s.source is invalid" % where)

    return problems

def _validate_checkpoint_gate(gate, where):
    p = []
    if not isinstance(gate, dict):
        return ["%s is not a dict" % where]
    p.extend(_unknown_fields(gate, CHECKPOINT_GATE_FIELDS, where))
    for f in CHECKPOINT_GATE_FIELDS:
        if f not in gate:
            p.append("%s missing field %s" % (where, f))

    trig = gate.get("start_trigger")
    trig_type = None
    at_dt = None
    if not isinstance(trig, dict):
        p.append("%s.start_trigger is not a dict" % where)
    else:
        trig_type = trig.get("type")
        tw = where + ".start_trigger"
        if trig_type == "fixed":
            p.extend(_unknown_fields(trig, CHECKPOINT_TRIGGER_FIXED_FIELDS, tw))
            for f in CHECKPOINT_TRIGGER_FIXED_FIELDS:
                if f not in trig:
                    p.append("%s missing field %s" % (tw, f))
            at_v = trig.get("at")
            at_dt = _ck_dt(at_v)
            if at_v is not None and at_dt is None:
                p.append("%s.at is not a valid ISO8601 datetime" % tw)
        elif trig_type == "predecessor_completion":
            p.extend(_unknown_fields(trig, CHECKPOINT_TRIGGER_PRED_FIELDS, tw))
            for f in CHECKPOINT_TRIGGER_PRED_FIELDS:
                if f not in trig:
                    p.append("%s missing field %s" % (tw, f))
            if not _ck_nonblank(trig.get("predecessor_record_id")):
                p.append("%s.predecessor_record_id is invalid" % tw)
        else:
            p.append("%s.type is invalid" % tw)
            trig_type = None

    obs_fields = [
        ("observation_start_planned_at", True),
        ("observation_started_at", False),
        ("earliest_judgment_at", False),
    ]
    dt_vals = {}
    for fn, _ in obs_fields:
        is_set = fn in gate and gate.get(fn) is not None
        v = gate.get(fn)
        parsed = _ck_dt(v) if is_set else None
        if is_set and parsed is None and v is not None:
            p.append("%s.%s is not a valid ISO8601 datetime" % (where, fn))
        dt_vals[fn] = {"is_set": is_set, "parsed": parsed, "raw": v}

    cv = gate.get("conditions_version")
    if not _ck_is_int(cv) or cv < 1:
        p.append("%s.conditions_version is invalid" % where)

    judgments = gate.get("judgments")
    if not isinstance(judgments, list):
        p.append("%s.judgments is not a list" % where)
    else:
        for i, j in enumerate(judgments):
            p.extend(_validate_checkpoint_judgment(j, "%s.judgments[%d]" % (where, i)))

    period = gate.get("observation_period_days")
    if not _ck_is_int(period) or period < 0:
        p.append("%s.observation_period_days is invalid" % where)

    conds = gate.get("conditions")
    if not isinstance(conds, list) or not conds:
        p.append("%s.conditions is not a list or is empty" % where)
        cond_ids = []
    else:
        cond_ids = []
        for i, c in enumerate(conds):
            p.extend(_validate_checkpoint_condition(c, gate, "%s.conditions[%d]" % (where, i)))
            if isinstance(c, dict) and isinstance(c.get("condition_id"), str):
                cond_ids.append(c.get("condition_id"))
        seen = set()
        dups = set()
        for cid in cond_ids:
            if cid in seen:
                dups.add(cid)
            seen.add(cid)
        if dups:
            p.append("%s.conditions contains duplicate condition_ids" % where)

    # Consistency checks
    planned_d = dt_vals["observation_start_planned_at"]
    started_d = dt_vals["observation_started_at"]
    earliest_d = dt_vals["earliest_judgment_at"]

    if trig_type == "fixed":
        if not planned_d["is_set"]:
            p.append("%s.observation_start_planned_at must be set for fixed trigger" % where)
        elif planned_d["raw"] is not None and at_dt is not None and planned_d["parsed"] is not None:
            if planned_d["parsed"] != at_dt:
                p.append("%s.observation_start_planned_at does not match start_trigger.at" % where)
        if not started_d["is_set"]:
            if not earliest_d["is_set"]:
                p.append("%s.earliest_judgment_at must be set when observation_started_at is unset" % where)

    elif trig_type == "predecessor_completion":
        if not started_d["is_set"]:
            if planned_d["is_set"]:
                p.append("%s.observation_start_planned_at must not be set when observation_started_at is unset" % where)
            if earliest_d["is_set"]:
                p.append("%s.earliest_judgment_at must not be set when observation_started_at is unset" % where)
        else:
            if not planned_d["is_set"]:
                p.append("%s.observation_start_planned_at must be set when observation_started_at is set" % where)
            elif planned_d["raw"] is not None and started_d["raw"] is not None and planned_d["parsed"] is not None and started_d["parsed"] is not None:
                if planned_d["parsed"] != started_d["parsed"]:
                    p.append("%s.observation_start_planned_at does not match observation_started_at" % where)

    if started_d["is_set"] and earliest_d["is_set"]:
        if started_d["parsed"] is not None and earliest_d["parsed"] is not None:
            if earliest_d["parsed"] < started_d["parsed"]:
                p.append("%s.earliest_judgment_at cannot be earlier than observation_started_at" % where)

    if _ck_is_int(period) and period == 0 and started_d["is_set"]:
        if not earliest_d["is_set"]:
            p.append("%s.earliest_judgment_at must be set when observation_period_days is 0 and observation_started_at is set" % where)
        elif started_d["raw"] is not None and earliest_d["raw"] is not None and started_d["parsed"] is not None and earliest_d["parsed"] is not None:
            if earliest_d["parsed"] != started_d["parsed"]:
                p.append("%s.earliest_judgment_at must equal observation_started_at when observation_period_days is 0" % where)

    return p

def _validate_checkpoint_role_table(ck, role, cwhere):
    p = []
    due = ck.get("due_at")
    lead = ck.get("lead_days")
    over = ck.get("overdue_version")
    gate = ck.get("gate")
    lifecycle = ck.get("lifecycle")

    if role in {"deadline", "schedule", "pre_stage"}:
        if due is None or _ck_dt(due) is None:
            p.append(f"{cwhere}: role '{role}' requires valid due_at")
        if lead is None or not _ck_is_int(lead) or lead < 0:
            p.append(f"{cwhere}: role '{role}' requires non-negative integer lead_days")
        if over is None or not _ck_is_int(over) or over < 1:
            p.append(f"{cwhere}: role '{role}' requires positive integer overdue_version")
        if gate is not None:
            p.append(f"{cwhere}: role '{role}' must not have gate")

    elif role == "goal":
        if gate is not None:
            p.append(f"{cwhere}: role 'goal' must not have gate")
        if over is None or not _ck_is_int(over) or over < 1:
            p.append(f"{cwhere}: role 'goal' requires positive integer overdue_version")
        if due is not None:
            if _ck_dt(due) is None:
                p.append(f"{cwhere}: role 'goal' has invalid due_at")
            if lead is None or not _ck_is_int(lead) or lead < 0:
                p.append(f"{cwhere}: role 'goal' with due_at requires non-negative integer lead_days")
        else:
            if lead is not None:
                p.append(f"{cwhere}: role 'goal' without due_at must not have lead_days")

    elif role == "gate":
        if lead is not None:
            p.append(f"{cwhere}: role 'gate' must not have lead_days")
        if over is not None:
            p.append(f"{cwhere}: role 'gate' must not have overdue_version")
        if not isinstance(gate, dict):
            p.append(f"{cwhere}: role 'gate' requires gate dict")

    if lifecycle == "occurred" and role != "schedule":
        p.append(f"{cwhere}: lifecycle 'occurred' only allowed for role 'schedule'")
    if role == "schedule" and lifecycle == "completed":
        p.append(f"{cwhere}: role 'schedule' cannot have lifecycle 'completed'")

    return p


def validate_body(record, where):
    problems = []
    body = record.get("body")
    canonicality = record.get("canonicality")
    if not isinstance(body, dict):
        return ["%s.body is not an object" % where]
    mode = body.get("mode")
    if mode not in BODY_MODES:
        return ["%s.body.mode is unknown: %r" % (where, mode)]
    # F019-02: the allowlist is per mode, so fields belonging to a
    # different mode (or to no mode) are rejected here.
    problems.extend(_unknown_fields(
        body, BODY_FIELDS_BY_MODE[mode], "%s.body(%s)" % (where, mode)))
    if canonicality in ("A", "B") and \
            (canonicality, mode) not in ALLOWED_COMBINATIONS:
        problems.append(
            "%s: canonicality %s with body.mode %s is a forbidden "
            "combination (R010-05)" % (where, canonicality, mode))
    if mode == "none":
        if not _is_nonblank_str(body.get("source_locator")):
            problems.append("%s.body(none) requires a non-blank "
                            "source_locator" % where)
    elif mode == "stored":
        if not _is_nonblank_str(body.get("store_locator")):
            problems.append("%s.body(stored) requires a non-blank "
                            "store_locator" % where)
        sha = body.get("sha256_at_storage")
        if not isinstance(sha, str) or not SHA256_RE.match(sha):
            problems.append("%s.body(stored).sha256_at_storage must "
                            "be 64 hex characters" % where)
        revision = body.get("revision")
        if not _is_int(revision) or revision < 1:
            problems.append("%s.body(stored).revision must be a "
                            "positive integer; got %r"
                            % (where, revision))
        if not _is_iso8601_with_tz(body.get("stored_at")):
            problems.append("%s.body(stored).stored_at must be "
                            "ISO 8601 with timezone" % where)
    elif mode == "in_place":
        if not _is_nonblank_str(body.get("locator")):
            problems.append("%s.body(in_place) requires a non-blank "
                            "locator" % where)
        if canonicality == "B":
            sha = body.get("sha256_last_checked")
            if not isinstance(sha, str) or not SHA256_RE.match(sha):
                problems.append(
                    "%s.body(in_place, B).sha256_last_checked must be "
                    "64 hex characters" % where)
            if not _is_iso8601_with_tz(body.get("sha256_last_checked_at")):
                problems.append(
                    "%s.body(in_place, B).sha256_last_checked_at must "
                    "be ISO 8601 with timezone" % where)
        elif canonicality == "A":
            # F012-01/F013-01: A-type in_place holds no last-checked
            # hash at all; its presence is a contract violation.
            for field in ("sha256_last_checked", "sha256_last_checked_at"):
                if field in body:
                    problems.append(
                        "%s.body(in_place, A) must not hold %s "
                        "(F012-01)" % (where, field))
    return problems


# -------------------------------------------------------- partial records --

def validate_partial_record(partial, parent, where):
    problems = []
    if not isinstance(partial, dict):
        return ["%s is not an object" % where]
    problems.extend(_unknown_fields(
        partial, PARTIAL_RECORD_FIELDS, where))
    for field in PARTIAL_RECORD_FIELDS:
        if field not in partial:
            problems.append("%s lacks %s" % (where, field))
    if not is_valid_ulid(partial.get("partial_record_id")):
        problems.append(
            "%s.partial_record_id is not a valid ULID (D3): %r"
            % (where, partial.get("partial_record_id")))
    # F019-03C: the partial record's own fields carry defined types.
    if "kind" in partial and not _is_nonblank_str(partial.get("kind")):
        problems.append("%s.kind must be a non-blank string" % where)
    if "taxonomy_version" in partial and \
            not _is_nonblank_str(partial.get("taxonomy_version")):
        problems.append("%s.taxonomy_version must be a non-blank "
                        "string" % where)
    if "provenance" in partial and \
            not _is_nonempty_provenance(partial.get("provenance")):
        problems.append("%s.provenance is missing/empty or of an "
                        "invalid type" % where)
    if "parent_record_id" in partial and \
            not isinstance(partial.get("parent_record_id"), str):
        problems.append("%s.parent_record_id must be a string" % where)
    if partial.get("parent_record_id") != parent.get("record_id"):
        problems.append(
            "%s.parent_record_id does not identify its parent record"
            % where)
    # F019-01 req. 4: the parent's body is type-checked before any
    # partial-record check descends into it.
    parent_body = parent.get("body")
    if not isinstance(parent_body, dict):
        parent_body = {}
    parent_mode = parent_body.get("mode")
    if parent_mode == "none":
        problems.append(
            "%s: a parent with body.mode 'none' cannot have partial "
            "records (F013-02)" % where)
    if "parent_revision" in partial:
        problems.extend("%s.%s" % (where, p) for p in
                        validate_parent_revision(partial["parent_revision"]))
        form = None
        if isinstance(partial.get("parent_revision"), dict):
            form = partial["parent_revision"].get("form")
        if form in ("stored", "in_place") and parent_mode in BODY_MODES \
                and form != parent_mode:
            problems.append(
                "%s.parent_revision.form %r does not match the "
                "parent's body.mode %r" % (where, form, parent_mode))
        # F019-03A: a stored partial must name the parent's CURRENT
        # stored revision, not just any revision of the right form.
        if form == "stored" and parent_mode == "stored":
            named = partial["parent_revision"].get("revision")
            current = parent_body.get("revision")
            if _is_int(named) and _is_int(current) and named != current:
                problems.append(
                    "%s.parent_revision.revision %r does not equal "
                    "the parent record's current body.revision %r"
                    % (where, named, current))
    if "source_range" in partial:
        problems.extend("%s.%s" % (where, p) for p in
                        validate_source_range(partial["source_range"]))
    return problems


# -------------------------------------------------------------- records --

def validate_record_v2(record, where="record"):
    problems = []
    if not isinstance(record, dict):
        return ["%s is not an object" % where]
    problems.extend(_unknown_fields(record, RECORD_FIELDS, where))
    rid = record.get("record_id")
    if not _is_nonblank_str(rid):
        problems.append("%s without record_id (a non-blank string "
                        "is required, F020-02)" % where)
        where = "%s[?]" % where
    else:
        where = "record %s" % rid
    source = record.get("source")
    if not isinstance(source, dict) or \
            not _is_nonblank_str(source.get("system")):
        problems.append("%s without source.system" % where)
    else:
        problems.extend(_unknown_fields(
            source, SOURCE_FIELDS, "%s.source" % where))
        if not _is_nonblank_str(source.get("locator")):
            problems.append("%s without source.locator" % where)
        # F020-02: the optional source fields carry declared types.
        # Present-but-null is NOT the same as absent for these:
        # resource_id / branch / revision are strings when present
        # (null is rejected); only path admits null by definition.
        for field in ("resource_id", "branch", "revision"):
            if field in source and \
                    not isinstance(source[field], str):
                problems.append(
                    "%s.source.%s must be a string when present; "
                    "got %r" % (where, field, source[field]))
        if "path" in source and source["path"] is not None and \
                not isinstance(source["path"], str):
            problems.append("%s with non-string source.path" % where)
    search = record.get("search")
    if not isinstance(search, dict) or \
            not isinstance(search.get("title"), str) or \
            not search["title"].strip():
        problems.append("%s without search.title" % where)
    else:
        problems.extend(_unknown_fields(
            search, SEARCH_FIELDS, "%s.search" % where))
        if "aliases" in search and (
                not isinstance(search["aliases"], list) or
                not all(isinstance(a, str) for a in search["aliases"])):
            problems.append("%s with invalid search.aliases" % where)
    if record.get("state") not in VALID_STATES:
        problems.append("%s with undefined state: %r"
                        % (where, record.get("state")))
    if record.get("canonicality") not in ("A", "B"):
        problems.append("%s.canonicality must be \"A\" or \"B\" "
                        "(R010-08); got %r"
                        % (where, record.get("canonicality")))
    if "source_kind" in record and \
            not isinstance(record["source_kind"], str):
        problems.append("%s.source_kind must be a string" % where)
    if "body" not in record:
        problems.append("%s lacks body" % where)
    else:
        problems.extend(validate_body(record, where))
    if "classification" not in record:
        problems.append("%s lacks classification" % where)
    else:
        problems.extend(validate_classification(
            record["classification"], where))
    if "access" in record:
        # Optional field (absent = UNDETERMINED, light spec 3.1);
        # when present it must satisfy validate_access in full --
        # an explicit null is a type violation, not an absence.
        problems.extend(validate_access(
            record["access"], where,
            record_id=record.get("record_id")))
    # Checkpoint revision (contract rev3 sections 7.3 / 10.2):
    # validate_checkpoint decides itself whether any checkpoint
    # marker is present; marker-free records are unaffected.
    problems.extend(validate_checkpoint(record, where))
    if "partial_records" in record:
        # F020-02: absent and null are different states. The field
        # is optional, but when present it must be an array -- an
        # explicit null is a type violation, not an absence.
        # F019-01: a non-list partial_records is reported and NOT
        # iterated -- the previous code fell through to iteration.
        partials = record["partial_records"]
        if not isinstance(partials, list):
            problems.append("%s.partial_records is not a list" % where)
        else:
            seen = set()
            for i, partial in enumerate(partials):
                problems.extend(validate_partial_record(
                    partial, record, "%s.partial_records[%d]" % (where, i)))
                pid = partial.get("partial_record_id") \
                    if isinstance(partial, dict) else None
                # Only well-typed (string) IDs enter the set; an
                # invalid value is already a problem above and must
                # never be used as a set member (F019-01 req. 3).
                if isinstance(pid, str):
                    if pid in seen:
                        problems.append(
                            "%s has duplicate partial_record_id %s"
                            % (where, pid))
                    seen.add(pid)
    return problems


# --------------------------------------------------------------- legacy --

def validate_legacy_index(index):
    """Identification-grade structural check for a 1.0-g1 index.

    Deliberately separate from the v2 validator: passing here means
    "structurally readable AS LEGACY", never "valid 3.0-g1".
    """
    problems = []
    records = index.get("records")
    if not isinstance(records, list):
        return ["legacy index.records is not a list"]
    seen = set()
    for record in records:
        if not isinstance(record, dict):
            problems.append("legacy record is not an object")
            continue
        rid = record.get("record_id")
        if not isinstance(rid, str) or not rid:
            problems.append("legacy record without record_id")
        elif rid in seen:
            problems.append("legacy record with duplicate record_id")
        if isinstance(rid, str):
            seen.add(rid)
        if record.get("state") not in VALID_STATES:
            problems.append("legacy record with undefined state")
        classification = record.get("classification")
        if not isinstance(classification, dict):
            problems.append("legacy record without classification")
        else:
            for field in ("owner_id", "domain_id", "asset_kind"):
                if field not in classification:
                    problems.append(
                        "legacy record without classification." + field)
    return problems


# ------------------------------------------------------------- dispatch --

def classify_schema(index):
    """Return (kind, problems): kind in {"v2", "legacy", "unknown"}.

    D1: schema_version is mandatory; unknown versions Fail Closed;
    legacy is identified as legacy and never silently converted.
    """
    if not isinstance(index, dict):
        return "unknown", ["index is not an object"]
    version = index.get("schema_version")
    if version == SCHEMA_V2:
        return "v2", validate_index_v2(index)
    if version == SCHEMA_LEGACY:
        return "legacy", validate_legacy_index(index)
    if version in SCHEMA_SUPERSEDED:
        return "unknown", [
            "schema_version %r is superseded by '4.0-g1' "
            "and is not accepted as the current schema kind; it "
            "is not silently converted (D1)" % (version,)]
    if version is None:
        return "unknown", ["schema_version is missing (mandatory, D1)"]
    return "unknown", ["unknown schema_version %r (Fail Closed, D1)"
                       % (version,)]


def validate_index_v2(index):
    problems = []
    records = index.get("records")
    if not isinstance(records, list):
        return ["index.records is not a list"]
    problems.extend(_unknown_fields(index, ENVELOPE_FIELDS, "index"))
    if "snapshot_at" in index and \
            not _is_iso8601_with_tz(index["snapshot_at"]):
        problems.append("index.snapshot_at must be ISO 8601 with "
                        "timezone")
    seen_ids = set()
    seen_partials = set()
    for record in records:
        problems.extend(validate_record_v2(record))
        if isinstance(record, dict):
            rid = record.get("record_id")
            # F019-01 req. 3: only string IDs are ever set members.
            if isinstance(rid, str):
                if rid in seen_ids:
                    problems.append("duplicate record_id %s" % rid)
                seen_ids.add(rid)
            partials = record.get("partial_records")
            if isinstance(partials, list):
                for partial in partials:
                    if isinstance(partial, dict):
                        pid = partial.get("partial_record_id")
                        if isinstance(pid, str):
                            if pid in seen_partials:
                                problems.append(
                                    "partial_record_id %s is not "
                                    "library-wide unique (D3)" % pid)
                            seen_partials.add(pid)
    return problems


def validate_index(index):
    """G2-validator entry point, extended to schema 3.0-g1.

    Returns (schema_kind, problems). schema_kind "v2" with no problems
    is the only combination that means 'valid 3.0-g1 index'.
    """
    return classify_schema(index)
