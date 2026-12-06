"""Schema 2.0-g1 validator for the librarian catalog index.

Phase 1 deliverable (design-review, section 8 items 1-4, 7-9).
This is the G2 validator extended to the new schema: a single entry
point (validate_index) dispatches on schema_version --

  * "2.0-g1"  -> full validation under the frozen design v1.7.4
                 (sections 3.2 / 3.3) and decisions D1-D5.
  * "1.0-g1"  -> identified as LEGACY. Structural identification only;
                 the data is never converted and never accepted as
                 2.0-g1 (D1 implementation conditions 3-4).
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
"""
import re
from datetime import datetime

SCHEMA_V2 = "2.0-g1"
SCHEMA_LEGACY = "1.0-g1"

VALID_STATES = ("ACTIVE", "MISSING", "STALE")
BODY_MODES = ("none", "stored", "in_place")
# R010-05 allowed combinations: (canonicality, body.mode)
ALLOWED_COMBINATIONS = {
    ("A", "none"), ("A", "in_place"),
    ("B", "stored"), ("B", "in_place"),
}
SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
ULID_RE = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")

# ------------------------------------------------------- F019-02 ----
# Field allowlists. A field outside the list for its level is a
# validation problem. Mirrored in schema_v2.json.
ENVELOPE_FIELDS = {"schema_version", "snapshot_at", "records"}
RECORD_FIELDS = {"record_id", "source", "search", "state",
                 "canonicality", "source_kind", "body",
                 "classification", "partial_records"}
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


# ---------------------------------------------------------------- body --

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
    "structurally readable AS LEGACY", never "valid 2.0-g1".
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
    """G2-validator entry point, extended to schema 2.0-g1.

    Returns (schema_kind, problems). schema_kind "v2" with no problems
    is the only combination that means 'valid 2.0-g1 index'.
    """
    return classify_schema(index)
