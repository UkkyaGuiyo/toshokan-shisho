"""Librarian L1 consultation engine (arrival layer only). Stdlib only.

Deterministic question-driven narrowing over a metadata-only index.
No document bodies or summaries are read, stored, or logged: only
record_id, classification, locator and path metadata.

Result contract (design draft v1.6 section 2; G2-compatible, R10,
C082-01):
  States are separated into three layers. (a) Dialogue control:
  "dialog_state" is "QUESTION" while a discriminating question is
  pending, else None; QUESTION is NOT a search status. (b) Search
  status ("search_status"): FOUND / AMBIGUOUS / NOT_FOUND / STALE /
  UNAVAILABLE. (c) Outcome ("outcome"): COMPLETE, or INVALID_QUERY
  (returned with search_status None). "status" is kept as a legacy
  alias: for terminal results it mirrors search_status, for a pending
  question it is "QUESTION" (the dialogue state). NOT_FOUND means a
  valid search scope was actually searched and zero candidates
  remained, never "does not exist" (Fail Closed); the result carries
  "searched_scope" saying which scope was searched. STALE follows the
  G2 trigger (external_index_search.py): if any record in the terminal
  candidate set is STALE, the terminal status is STALE, including
  mixed ACTIVE/STALE sets. UNAVAILABLE means the index itself could
  not be read, so no matching was performed at all.

Question selection (R01, design v1.5 section 1): for a question q let
C_a be the candidate set remaining after answer a. The score is
S(q) = |C| - max_a |C_a|. Selection order: (1) applicable questions
from the approved rule base, (2) drop already-asked questions and
questions that cannot reduce the candidate set, (3) maximum S(q),
(4) ties broken by the rule base's axis priority, (5) if a tie still
cannot be resolved, no question is chosen and the consultation ends
AMBIGUOUS with the candidates presented. Questions inducing the same
bipartition of the candidate set are the same question; the canonical
representative is the one with the highest axis priority, then the
lexicographically smallest value. Candidates whose classification
value is UNKNOWN (missing, or a sentinel such as "unclassified" /
"unassigned") are never excluded for mismatching an answer: they are
kept on both sides of a question (safe side), and UNKNOWN values are
never offered as question values.

Return caps (design v1.5 section 1.7, total cap added for C081-03;
role-based reduction for review R87 F01/F02/F03): candidate lists are
capped at MAX_CANDIDATES_RETURNED entries; above the cap the result
falls back to a summary form (counts aggregated by classification)
and the full list is not returned. Display fields are capped at
MAX_FIELD_CHARS characters each, but reference fields (record_id,
locator) and question discriminative values are NEVER cut: they are
kept intact or omitted whole with an explicit omission marker (see
enforce_response_cap). Whenever a cap cuts anything, the result
carries "truncated": true.

Index contract (review R03 F05): the formal entrance accepts only the
explicitly supported schema_version ("1.0-g1", G2-verified); an
unknown or missing version is UNAVAILABLE (Fail Closed). A simple
index without that version is accepted only under an explicit
test-only mode, which the production/CLI entrance never enables.
unavailable_sources is NOT an index field (the G2 INDEX_FIELDS do
not contain it): it is a query-time external argument, mirroring
external_index_search.search_index (operator decision). When
the terminal candidate set contains a record from a source declared
unavailable, the result is UNAVAILABLE with the candidates still
presented -- present but unverified, never FOUND; a search that
matches nothing remains NOT_FOUND.
"""
from __future__ import annotations

import json
import re
import sys
import unicodedata
import uuid
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

_TERMS = re.compile(r"[a-z0-9]+|[一-龠々ぁ-ゖァ-ヺー]{2,}")
_IGNORE = {"and", "the", "for", "with", "of", "in", "to", "is", "on", "a",
           "md", "py", "yaml", "json", "txt"}

CATEGORICAL_AXES = ("source.system", "owner_id", "domain_id", "asset_kind",
                    "path_prefix")
ALL_AXES = CATEGORICAL_AXES + ("title_term",)

# Return caps (design v1.5 section 1.7). Explicit constants, not magic
# numbers buried in the flow.
MAX_CANDIDATES_RETURNED = 20
MAX_FIELD_CHARS = 200
# Total response cap (C081-03, design v1.6 section 1.7): the whole
# serialized response -- candidates, question, evidence refs and trace
# included -- must never exceed this many characters. Per-part caps
# alone leave the trace/evidence path as a leak, so the total is
# enforced on every return path.
MAX_RESPONSE_CHARS = 8000

# Classification values that mean "not classified" rather than a real
# value (R01: UNKNOWN candidates are kept on the safe side).
UNKNOWN_VALUES = {"", "unclassified", "unassigned", "unknown"}


def normalize(value):
    """Same normalization contract as the G2 searcher."""
    if not isinstance(value, str):
        return ""
    value = unicodedata.normalize("NFKC", value).casefold()
    value = value.replace("_", " ").replace("-", " ")
    return re.sub(r"\s+", " ", value).strip()


def terms(value):
    """Literal metadata terms only (aligned with G2; not morphological analysis)."""
    return set(_TERMS.findall(normalize(value))) - _IGNORE


def axis_value(record, axis):
    if axis == "source.system":
        return record["source"]["system"]
    if axis in ("owner_id", "domain_id", "asset_kind"):
        return record["classification"][axis]
    if axis == "path_prefix":
        path = record["source"].get("path")
        if not path:
            return None
        return path.split("/", 1)[0] if "/" in path else "(root)"
    raise ValueError("not a categorical axis: " + axis)


def is_unknown_value(value):
    """True when a classification value means UNKNOWN / not classified."""
    if value is None:
        return True
    return isinstance(value, str) and value.strip().casefold() in UNKNOWN_VALUES


def metadata_terms(record):
    out = terms(record["search"]["title"])
    for alias in record["search"].get("aliases", []):
        out |= terms(alias)
    if record["source"].get("path"):
        out |= terms(record["source"]["path"])
    return out


def public_record(record):
    """Metadata-only view returned to the caller (never a body or summary)."""
    return {
        "record_id": record["record_id"],
        "title": record["search"]["title"],
        "locator": record["source"]["locator"],
        "source_system": record["source"]["system"],
        "owner_id": record["classification"]["owner_id"],
        "domain_id": record["classification"]["domain_id"],
        "asset_kind": record["classification"]["asset_kind"],
        "state": record["state"],
    }


PROTECTED_FIELDS = ("record_id", "locator")


def return_record(record):
    """public_record with the per-field length cap applied.

    Returns (view, truncated). A field cut by the cap is shortened to
    MAX_FIELD_CHARS characters; the caller surfaces the truncation in
    the result's "truncated" marker. Reference fields (record_id,
    locator) are NEVER cut (review R85 F01): cutting an identifier breaks
    the reference the FOUND result exists to carry.
    """
    view = public_record(record)
    truncated = False
    for key, value in view.items():
        if key in PROTECTED_FIELDS:
            continue
        if isinstance(value, str) and len(value) > MAX_FIELD_CHARS:
            view[key] = value[:MAX_FIELD_CHARS]
            truncated = True
    return view, truncated


def _serialized_len(obj):
    return len(json.dumps(obj, ensure_ascii=False, default=str))


# review R87 F02 / review R03 F02: the length that matters is the JSON-SERIALIZED
# length, never the raw character count. A value of 3,500 quote
# characters is 3,500 raw characters but 7,000 serialized ones, and
# the question text / explanation embed the value again, so a raw
# length check cannot guarantee the question fits the response cap.
# A candidate question is therefore offered only when the complete
# serialized question response -- measured by running
# enforce_response_cap over the exact envelope _advance would return
# -- keeps the question object intact (see _question_offerable).
# MAX_QUESTION_VALUE_CHARS remains as a cheap pre-filter, now applied
# to the serialized value length.
MAX_QUESTION_VALUE_CHARS = MAX_RESPONSE_CHARS - 1500

# Display-only string fields: truncating these never changes what the
# response *means* (no identifier, no discriminative value).
_DISPLAY_FIELDS = ("note", "reason", "error")


def enforce_response_cap(result):
    """Enforce MAX_RESPONSE_CHARS on a whole response (C081-03).

    review R87 F01/F02/F03: reduction is by FIELD ROLE, never a uniform
    string cut.
      - display text (note / reason / error, question text and
        explanation, record title): may be truncated;
      - candidate lists, summaries, related lists, trace: replaced
        whole by a count / omission marker -- aggregate keys are
        never truncated individually (truncated keys could collide
        and merge distinct classification values);
      - record_id and locator: NEVER truncated. If one cannot fit
        intact, it is omitted whole with an explicit
        "<field>_omitted_by_total_cap" marker; the surviving
        record_id is the re-fetch handle for the locator. If even
        the record_id cannot fit, the whole record is omitted with
        "record_omitted_by_total_cap" (an explicit cannot-return,
        never a silently shortened reference);
      - a question's discriminative value: NEVER truncated. If a
        question cannot fit with its value intact, the question is
        omitted whole with "question_omitted_by_total_cap".
    The search status / outcome are never changed by capping
    (LIB-T13). The final skeleton contains only small contract
    fields and omission markers, so it fits by construction and is
    re-measured before returning. Sets "truncated": true and
    "response_capped": true whenever anything is reduced.
    """
    if _serialized_len(result) <= MAX_RESPONSE_CHARS:
        return result
    out = dict(result)
    out["truncated"] = True
    out["response_capped"] = True

    # (1) Trace: count form first, then whole omission.
    trace = out.get("trace")
    if isinstance(trace, dict) and trace.get("steps"):
        out["trace"] = {"seed": trace.get("seed"),
                        "steps_count": len(trace["steps"]), "steps": []}
    if _serialized_len(out) <= MAX_RESPONSE_CHARS:
        return out
    if isinstance(out.get("trace"), dict):
        steps = out["trace"].get("steps") or []
        out["trace"] = {"steps_count": len(steps), "steps": [],
                        "trace_omitted_by_total_cap": True}

    # (2) Lists and aggregates: omit whole, keep only the count.
    for key in ("candidates", "candidates_summary", "related"):
        if key in out:
            value = out.pop(key)
            out[key + "_omitted_by_total_cap"] = (
                len(value) if isinstance(value, list)
                else value.get("total", 0) if isinstance(value, dict) else 0)
    if _serialized_len(out) <= MAX_RESPONSE_CHARS:
        return out

    # (3) Display-only strings: safe to truncate.
    for key in _DISPLAY_FIELDS:
        value = out.get(key)
        if isinstance(value, str) and len(value) > MAX_FIELD_CHARS:
            out[key] = value[:MAX_FIELD_CHARS]
    record = out.get("record")
    if isinstance(record, dict):
        record = dict(record)
        title = record.get("title")
        if isinstance(title, str) and len(title) > MAX_FIELD_CHARS:
            record["title"] = title[:MAX_FIELD_CHARS]
        out["record"] = record
    question = out.get("question")
    if isinstance(question, dict):
        question = dict(question)
        for key in ("text", "explains"):
            value = question.get(key)
            if isinstance(value, str) and len(value) > MAX_FIELD_CHARS:
                question[key] = value[:MAX_FIELD_CHARS]
        out["question"] = question
    if _serialized_len(out) <= MAX_RESPONSE_CHARS:
        return out

    # (4) Protected references: omit whole, never truncate. The
    # locator goes first (the record_id remains as the re-fetch
    # handle); the record_id goes only if nothing else suffices.
    record = out.get("record")
    if isinstance(record, dict) and "locator" in record:
        record = dict(record)
        record.pop("locator")
        record["locator_omitted_by_total_cap"] = True
        out["record"] = record
    if _serialized_len(out) <= MAX_RESPONSE_CHARS:
        return out
    if isinstance(out.get("record"), dict):
        out.pop("record")
        out["record_omitted_by_total_cap"] = True
    if _serialized_len(out) <= MAX_RESPONSE_CHARS:
        return out

    # (5) A question whose value cannot fit intact is omitted whole.
    if isinstance(out.get("question"), dict):
        out.pop("question")
        out["question_omitted_by_total_cap"] = True
    if _serialized_len(out) <= MAX_RESPONSE_CHARS:
        return out

    # (6) Skeleton fallback, built ONLY from small contract fields
    # and omission markers, so it fits by construction (review R87 F02:
    # the old skeleton kept the record verbatim and could itself
    # exceed the cap). Re-measured as a final guarantee.
    minimal = {k: out[k] for k in
               ("outcome", "search_status", "dialog_state", "status")
               if k in out}
    minimal["truncated"] = True
    minimal["response_capped"] = True
    minimal["skeleton_fallback"] = True
    if isinstance(out.get("candidate_count"), int):
        minimal["candidate_count"] = out["candidate_count"]
    for key, value in out.items():
        if key.endswith("_omitted_by_total_cap") and \
                isinstance(value, (bool, int)):
            minimal[key] = value
    note = out.get("note")
    if isinstance(note, str):
        minimal["note"] = note[:MAX_FIELD_CHARS]
    assert _serialized_len(minimal) <= MAX_RESPONSE_CHARS
    return minimal


class RuleBase:
    """External, versioned rule file. The engine never writes to it."""

    def __init__(self, data):
        if data.get("schema_version") != "1.0-l1":
            raise ValueError("rule base schema mismatch")
        self.data = data
        self.version = data.get("version")
        self.axis_priority = list(data.get("axis_priority", []))
        unknown = [a for a in self.axis_priority if a not in ALL_AXES]
        if unknown:
            raise ValueError("unknown axes in axis_priority: %r" % unknown)
        self.max_questions = int(data.get("max_questions", 12))
        self.axis_rules = {r["axis"]: r for r in data.get("axis_rules", [])}
        missing = [a for a in self.axis_priority if a not in self.axis_rules]
        if missing:
            raise ValueError("axis_rules missing for axes: %r" % missing)
        self.seed_rules = list(data.get("seed_rules", []))
        ids = [r["rule_id"] for r in self.axis_rules.values()] + \
              [r["rule_id"] for r in self.seed_rules]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate rule_id in rule base")
        for rule in self.seed_rules:
            if not rule.get("basis"):
                raise ValueError("seed rule without basis: " + rule["rule_id"])

    @classmethod
    def load(cls, path):
        return cls(json.loads(Path(path).read_text(encoding="utf-8")))

    def axis_rule_id(self, axis):
        return self.axis_rules[axis]["rule_id"]


def seed_candidates(index, request, rules):
    """Return (records, seed_info). Stages, in order:
    1. seed_rules: approved-phrase rules from the rule base (exact
       normalized match, like the G2 approved-alias stage).
    2. exact: literal record_id / official title / alias (G2 stages 1-3).
    3. term: records sharing at least one literal metadata term with the
       request. Consultation then narrows by questions, so a broad seed
       is acceptable here (unlike one-shot search).
    MISSING records are never seeded.
    """
    rows = [r for r in index["records"] if r["state"] != "MISSING"]
    by_id = {r["record_id"]: r for r in rows}
    q_norm = normalize(request)

    for rule in rules.seed_rules:
        if q_norm == normalize(rule["match_text"]):
            picked = [by_id[rid] for rid in rule["record_ids"] if rid in by_id]
            return picked, {"stage": "seed_rule", "rule_id": rule["rule_id"]}

    q_raw = request.strip().casefold()
    exact = [r for r in rows
             if q_raw in (r["record_id"].casefold(), r["search"]["title"].casefold())
             or q_norm == normalize(r["search"]["title"])
             or q_norm in {normalize(a) for a in r["search"].get("aliases", [])}]
    if exact:
        return exact, {"stage": "exact", "rule_id": None}

    qterms = terms(request)
    if not qterms:
        return [], {"stage": "term", "rule_id": None}
    picked = [r for r in rows if metadata_terms(r) & qterms]
    return picked, {"stage": "term", "rule_id": None}


def _partition(candidates, axis, value):
    """(kept_on_yes, kept_on_no) record_id sets for one question.

    For categorical axes, candidates whose axis value is UNKNOWN are
    kept on both sides (R01 safe side). For title_term, term presence
    in the title/aliases is definite metadata, so the two sides form a
    plain partition.
    """
    all_ids = {r["record_id"] for r in candidates}
    if axis == "title_term":
        yes = {r["record_id"] for r in candidates
               if value in terms(r["search"]["title"])
               or any(value in terms(a) for a in r["search"].get("aliases", []))}
        return yes, all_ids - yes
    match = {r["record_id"] for r in candidates
             if axis_value(r, axis) == value}
    unknown = {r["record_id"] for r in candidates
               if is_unknown_value(axis_value(r, axis))}
    return match | unknown, (all_ids - match) | unknown


def _signature(kept_yes, kept_no):
    """Identity of a question: the bipartition it induces (mirror
    questions, whose yes/no sides are swapped, are the same question)."""
    return frozenset((frozenset(kept_yes), frozenset(kept_no)))


def _question_values(candidates, axis):
    """Values that may be asked about on one axis, in canonical order.
    UNKNOWN classification values are never offered as question values.
    """
    if axis == "title_term":
        all_terms = set()
        for r in candidates:
            all_terms |= terms(r["search"]["title"])
            for a in r["search"].get("aliases", []):
                all_terms |= terms(a)
        return sorted(all_terms)
    values = {axis_value(r, axis) for r in candidates}
    return sorted((v for v in values if not is_unknown_value(v)),
                  key=lambda v: str(v))


def _question_offerable(axis, value, rule_id, splits, candidate_count,
                        trace):
    """True when a question on (axis, value) can actually be returned.

    review R03 F02 (FIX 1/2/5): the decision is made on the JSON-serialized
    question as a whole, at selection time, by running the real
    response cap over the exact envelope a QUESTION result would
    carry. The question is offerable only when the capped result
    still has dialog_state QUESTION and a complete question object
    whose discriminative value is byte-identical -- so the invariant
    "dialog_state == QUESTION implies a complete question object"
    holds by construction, not by hope. (The cap may truncate the
    display text / explanation; those are derived display fields and
    truncating them does not change what the question asks.)
    """
    question = {"axis": axis, "value": value, "rule_id": rule_id,
                "splits": splits, "candidate_count": candidate_count}
    question["text"] = question_text(question)
    question["explains"] = question_explanation(question)
    envelope = {"outcome": "COMPLETE", "search_status": None,
                "dialog_state": "QUESTION", "status": "QUESTION",
                "question": question,
                "trace": trace if trace is not None
                else {"seed": None, "steps": []}}
    capped = enforce_response_cap(envelope)
    kept = capped.get("question")
    return (capped.get("dialog_state") == "QUESTION"
            and isinstance(kept, dict)
            and kept.get("axis") == axis
            and kept.get("value") == value)


def choose_question(candidates, rules, asked, trace=None):
    """Deterministically choose the next discriminating question.

    Implements design v1.5 section 1 (R01): S(q) = |C| - max_a |C_a|,
    selection order (1) applicable questions (2) minus already-asked
    and non-reducing questions (3) maximum S(q) (4) rule-base axis
    priority (5) an unresolved tie returns None, and the caller ends
    the consultation AMBIGUOUS with the candidates presented.
    A question that cannot be returned complete within the response
    cap is excluded at this selection stage (review R03 F02 FIX 2); the
    deterministic order then picks the next candidate, or none.
    Returns a question dict or None.
    """
    n = len(candidates)
    if n < 2:
        return None

    asked_signatures = set()
    for axis, value in asked:
        if axis in rules.axis_priority:
            kept_yes, kept_no = _partition(candidates, axis, value)
            if kept_yes and kept_no:
                asked_signatures.add(_signature(kept_yes, kept_no))

    by_signature = {}
    for prio, axis in enumerate(rules.axis_priority):
        for value in _question_values(candidates, axis):
            if (axis, value) in asked:
                continue
            if isinstance(value, str) and \
                    _serialized_len(value) > MAX_QUESTION_VALUE_CHARS:
                # Cheap pre-filter on the SERIALIZED length (review R03
                # F02): past this, the value alone nearly fills the
                # response cap, so no complete question can carry it.
                # The deciding check is _question_offerable below.
                continue
            kept_yes, kept_no = _partition(candidates, axis, value)
            # A question must be able to reduce the candidate set:
            # neither answer may keep everything or nothing.
            if not kept_yes or not kept_no:
                continue
            if len(kept_yes) == n and len(kept_no) == n:
                continue
            if not _question_offerable(
                    axis, value, rules.axis_rule_id(axis),
                    {"yes": len(kept_yes), "no": len(kept_no)}, n, trace):
                # review R03 F02 FIX 2: a question whose complete
                # serialized form cannot fit the response cap is
                # excluded here, at selection time -- never asked
                # and then silently dropped by the cap.
                continue
            signature = _signature(kept_yes, kept_no)
            if signature in asked_signatures:
                continue
            score = n - max(len(kept_yes), len(kept_no))
            entry = {"axis": axis, "value": value, "prio": prio,
                     "score": score, "kept_yes": kept_yes,
                     "kept_no": kept_no}
            # Iteration is in (priority, value) order, so the first
            # entry seen for a signature is the canonical one.
            by_signature.setdefault(signature, entry)

    if not by_signature:
        return None
    entries = list(by_signature.values())
    best_score = max(e["score"] for e in entries)
    tier = [e for e in entries if e["score"] == best_score]
    best_prio = min(e["prio"] for e in tier)
    tier = [e for e in tier if e["prio"] == best_prio]
    if len(tier) != 1:
        # Design step (5): the rules give no further basis to choose;
        # present the candidates instead of picking arbitrarily.
        return None
    chosen = tier[0]
    return {
        "axis": chosen["axis"],
        "value": chosen["value"],
        "rule_id": rules.axis_rule_id(chosen["axis"]),
        "splits": {"yes": len(chosen["kept_yes"]),
                   "no": len(chosen["kept_no"])},
        "candidate_count": n,
        "_yes_ids": chosen["kept_yes"],
        "_no_ids": chosen["kept_no"],
    }


def question_text(question):
    axis, value = question["axis"], question["value"]
    if axis == "title_term":
        return "タイトル（または別名）に「%s」を含む資料ですか" % value
    return "分類 %s が「%s」である資料ですか" % (axis, value)


def question_explanation(question):
    text = ("候補 %d 件を、%s = %s の側 %d 件と、それ以外 %d 件に分けます"
            % (question["candidate_count"], question["axis"], question["value"],
               question["splits"]["yes"], question["splits"]["no"]))
    if question["splits"]["yes"] + question["splits"]["no"] > question["candidate_count"]:
        text += "（分類が不明の候補は、どちらの回答でも残ります）"
    return text


VALID_STATES = ("ACTIVE", "MISSING", "STALE")

# A formal index carries this schema_version (the G0/G2 contract).
# review R03 F05(A): at the formal entrance ONLY this explicitly supported
# version is accepted (and G2-verified); an unknown or missing
# schema_version is UNAVAILABLE -- Fail Closed. A unit-test simple
# index is accepted only when the caller explicitly declares
# test-only mode; the production/CLI entrance never does.
FORMAL_INDEX_SCHEMA = "1.0-g1"


def _formal_index_reason(index):
    """Run the bundled index verifier over a formal index.

    The verifier (index_verifier.py, shipped with this package)
    checks the formal index contract: duplicate record_ids, the
    state and classification vocabularies, per-source-system
    record_id / locator shapes, alias types, and unexpected
    fields. Returns None when it passes, else a reason.
    """
    try:
        from index_verifier import verify
        verify(index)
    except Exception as exc:  # ValueError, ImportError...
        return "formal index failed verification: %s" % exc
    return None


def index_unavailable_reason(index, test_only=False):
    """None when the index is structurally readable, else a reason.

    UNAVAILABLE (R10) is for an index that cannot be read as an index
    at all; it is never conflated with NOT_FOUND.
    """
    if not isinstance(index, dict):
        return "index is not an object"
    records = index.get("records")
    if not isinstance(records, list):
        return "index.records is not a list"
    if "unavailable_sources" in index:
        # review R03 F05(B), operator decision: unavailable_sources
        # is NOT an index field. Following the G2 contract it is a
        # query-time external argument (external_index_search.search_index
        # takes it as a parameter; the G2 INDEX_FIELDS do not contain
        # it, and the formal verify rejects it as an extra field).
        # An index carrying it is a contract violation in both modes:
        # Fail Closed here, with the reason stated.
        return ("index carries unavailable_sources: not an index field "
                "(G2 contract); pass it as a query-time external argument")
    seen_ids = set()
    for record in records:
        if not isinstance(record, dict):
            return "index record is not an object"
        if not isinstance(record.get("record_id"), str) or \
                not record["record_id"]:
            return "index record without record_id"
        if record["record_id"] in seen_ids:
            return "index record with duplicate record_id"
        seen_ids.add(record["record_id"])
        # review R87 F05: state is a closed vocabulary; an undefined state
        # string must not flow through to a FOUND answer.
        if record.get("state") not in VALID_STATES:
            return "index record with undefined state"
        source = record.get("source")
        if not isinstance(source, dict) or not isinstance(source.get("system"), str) \
                or not source["system"]:
            return "index record without source.system"
        # review R85 F05: source.locator is dereferenced on every return
        # path; a missing locator must be UNAVAILABLE here, never a
        # KeyError deep in the engine. review R87 F05: an EMPTY locator is
        # equally not a reference.
        if not isinstance(source.get("locator"), str) or \
                not source["locator"].strip():
            return "index record without source.locator"
        # review R87 F05: source.path is consumed as a string (terms,
        # path_prefix axis); an integer path must be rejected here,
        # not crash or silently pass.
        if "path" in source and source["path"] is not None and \
                not isinstance(source["path"], str):
            return "index record with non-string source.path"
        search = record.get("search")
        if not isinstance(search, dict) or not isinstance(search.get("title"), str) \
                or not search["title"].strip():
            return "index record without search.title"
        # review R87 F05: aliases are iterated as strings on every seed
        # path; null / integer aliases raised TypeError deep in the
        # engine. They are rejected here instead.
        if "aliases" in search:
            if not isinstance(search["aliases"], list) or \
                    not all(isinstance(a, str) for a in search["aliases"]):
                return "index record with invalid search.aliases"
        classification = record.get("classification")
        if not isinstance(classification, dict):
            return "index record without classification"
        for field in ("owner_id", "domain_id", "asset_kind"):
            if field in classification and \
                    not isinstance(classification[field], (str, type(None))):
                return "index record with non-string classification." + field
            if field not in classification:
                return "index record without classification." + field
    if index.get("schema_version") == FORMAL_INDEX_SCHEMA:
        return _formal_index_reason(index)
    if test_only:
        # Explicit test-only mode (review R03 F05(A)): a unit-test simple
        # index is accepted ONLY because the caller declared this
        # mode. The production/CLI entrance never does.
        return None
    # review R03 F05(A): at the formal entrance, an unknown or missing
    # schema_version is Fail Closed. A version this engine does not
    # know must never be answered from a structural-only reading --
    # that is exactly how a 9.9 index came to be answered FOUND.
    return ("index schema_version is missing or unsupported at the "
            "formal entrance: %r" % (index.get("schema_version"),))


class SessionLogger:
    """Append-only JSONL session record (R07 minimal set).

    Only the verification minimum is recorded: session id, timestamp,
    question id (sequence), applied rule id and rule-base version,
    the classification axis/value a question discriminates on, answer
    kind, candidate counts, the target record_id of a FOUND result,
    and the result state. No request text, no answer free text, no
    candidate id lists, no titles, no bodies.
    """

    def __init__(self, path):
        self.path = Path(path) if path else None
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)

    def emit(self, event):
        if self.path:
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(event, ensure_ascii=False) + "\n")


def _aggregate_sort_key(item):
    """Deterministic ordering for the candidate-summary aggregates.

    Test-only simple indexes admit classification values that mix
    strings and None, and sorting those directly raises TypeError
    (review R58 F058-01). The key separates None from every string
    WITHOUT stringifying it: the aggregate keys themselves are
    returned unchanged, so a None classification stays
    distinguishable from a literal "None" value."""
    value = item[0]
    if value is None:
        return (1, "")
    if isinstance(value, str):
        return (0, value)
    return (0, str(value))


class Consultation:
    """One consultation session over a fixed candidate set."""

    def __init__(self, index, request, rules, session_log=None,
                 relations=None, test_only=False, unavailable_sources=()):
        self.rules = rules
        self.index = index
        # review R03 F05(A): test-only mode must be declared explicitly by
        # the caller; it is what allows a unit-test simple index.
        self.test_only = test_only
        # review R03 F05(B): unavailable_sources arrives as a query-time
        # external argument (G2-style), never as an index field. The
        # value names source systems; mirroring the G2 validation, an
        # unknown system name is a caller error, raised here rather
        # than silently ignored. Known systems are the G2 pair plus
        # any system actually present in this index.
        if isinstance(unavailable_sources, str):
            unavailable_sources = [unavailable_sources]
        known_systems = {"notion", "github"}
        if isinstance(index, dict) and \
                isinstance(index.get("records"), list):
            for record in index["records"]:
                if isinstance(record, dict) and \
                        isinstance(record.get("source"), dict) and \
                        isinstance(record["source"].get("system"), str):
                    known_systems.add(record["source"]["system"])
        unknown_systems = [s for s in unavailable_sources
                           if s not in known_systems]
        if unknown_systems:
            raise ValueError(
                "unavailable_sources must contain known systems only: "
                "%r" % (unknown_systems,))
        self.unavailable_sources = frozenset(unavailable_sources)
        # LIB-L2 (optional): a relations.RelationBase. When given, a
        # FOUND result carries the reached record's related records.
        # When None, behaviour is exactly the L1 behaviour.
        self.relations = relations
        self.request = request
        self.session_id = uuid.uuid4().hex
        self.logger = SessionLogger(session_log)
        self.trace = {"seed": None, "steps": []}
        self.asked = set()
        self.question_count = 0
        self.pending = None
        self.result = None
        self.candidates = []
        self._start(index)

    def _log(self, event):
        event = {"session_id": self.session_id,
                 "ts": datetime.now(timezone.utc).isoformat(), **event}
        self.logger.emit(event)

    def _start(self, index):
        start_event = {"event": "session_start",
                       "rules_version": self.rules.version}
        if self.unavailable_sources:
            start_event["unavailable_sources"] = \
                sorted(self.unavailable_sources)
        self._log(start_event)
        if not isinstance(self.request, str) or not self.request.strip():
            # INVALID_QUERY is an outcome, not a search status (R10).
            self.result = enforce_response_cap(
                {"outcome": "INVALID_QUERY", "search_status": None,
                 "dialog_state": None,
                 "status": None, "trace": self.trace})
            self._log({"event": "result", "result_state": "INVALID_QUERY",
                       "rules_version": self.rules.version,
                       "candidate_count": 0})
            return
        reason = index_unavailable_reason(index, test_only=self.test_only)
        if reason is not None:
            self.result = enforce_response_cap(
                {"outcome": "COMPLETE", "search_status": "UNAVAILABLE",
                 "dialog_state": None,
                 "status": "UNAVAILABLE", "trace": self.trace,
                           "note": "索引が読めないため、照合自体が成立しなかった",
                           "reason": reason})
            self._log({"event": "result", "result_state": "UNAVAILABLE",
                       "rules_version": self.rules.version,
                       "candidate_count": 0})
            return
        self.candidates, seed = seed_candidates(index, self.request, self.rules)
        self.trace["seed"] = seed
        self._log({"event": "seed", "stage": seed["stage"],
                   "rule_id": seed["rule_id"],
                   "candidate_count": len(self.candidates)})
        if not self.candidates and not terms(self.request):
            # review R85 F04: no searchable term could be extracted, so no
            # matching was performed at all. That is INVALID_QUERY,
            # never NOT_FOUND ("searched and found zero").
            self.result = enforce_response_cap(
                {"outcome": "INVALID_QUERY", "search_status": None,
                 "dialog_state": None, "status": None,
                 "trace": self.trace,
                 "reason": "no_searchable_terms",
                 "note": "依頼から検索用語を抽出できなかったため、照合自体が成立しなかった"})
            self._log({"event": "result", "result_state": "INVALID_QUERY",
                       "rules_version": self.rules.version,
                       "candidate_count": 0})
            return
        self._advance()

    def _log_result(self, status):
        event = {"event": "result", "result_state": status,
                 "rules_version": self.rules.version,
                 "candidate_count": len(self.candidates)}
        if status == "FOUND" and self.candidates:
            event["target_id"] = self.candidates[0]["record_id"]
        if status == "FOUND" and self.result is not None \
                and "related_total" in self.result:
            # R07 minimal set: a count only, never the related ids.
            event["related_count"] = self.result["related_total"]
        self._log(event)

    def _finish(self, status, **extra):
        result = {"outcome": "COMPLETE", "search_status": status,
                  "dialog_state": None,
                  "status": status, "trace": self.trace, **extra}
        if self.unavailable_sources:
            # Echo the query-time declaration on every terminal
            # result, so a NOT_FOUND reached while a source was
            # declared unavailable is distinguishable from a plain
            # NOT_FOUND (review R03 F05(B)).
            result["unavailable_sources"] = sorted(self.unavailable_sources)
        result = enforce_response_cap(result)
        self.result = result
        self._log_result(status)
        return result

    def _unavailable_hit(self):
        """Any remaining candidate sits in a source declared
        unavailable via the external argument (review R03 F05(B))."""
        return any(r["source"]["system"] in self.unavailable_sources
                   for r in self.candidates)

    def _candidates_payload(self):
        """Candidate return under the section 1.7 caps.

        At or below MAX_CANDIDATES_RETURNED the list is returned.
        Above the cap the return falls back to a summary form (total
        count plus classification aggregates) and the full list is not
        returned. "truncated" is set whenever a cap cut anything.
        """
        rows = self._sorted_candidates()
        total = len(rows)
        if total > MAX_CANDIDATES_RETURNED:
            summary = {
                "total": total,
                "by_source_system": dict(sorted(Counter(
                    r["source"]["system"] for r in rows).items(),
                    key=_aggregate_sort_key)),
                "by_domain_id": dict(sorted(Counter(
                    r["classification"]["domain_id"] for r in rows).items(),
                    key=_aggregate_sort_key)),
                "by_asset_kind": dict(sorted(Counter(
                    r["classification"]["asset_kind"] for r in rows).items(),
                    key=_aggregate_sort_key)),
                "by_state": dict(sorted(Counter(
                    r["state"] for r in rows).items(),
                    key=_aggregate_sort_key)),
            }
            return {"candidates_summary": summary,
                    "candidate_count": total, "truncated": True}
        views = []
        truncated = False
        for record in rows:
            view, cut = return_record(record)
            views.append(view)
            truncated = truncated or cut
        return {"candidates": views, "candidate_count": total,
                "truncated": truncated}

    def _finish_candidates(self, status, note=None):
        if status != "UNAVAILABLE" and self.unavailable_sources \
                and self._unavailable_hit():
            # G2 _resolve order (review R03 F05(B)): UNAVAILABLE takes
            # priority over FOUND / AMBIGUOUS / STALE when the
            # terminal candidate set contains a record from a source
            # declared unavailable. The candidates are still
            # presented; what changes is the status -- present but
            # unverified, never FOUND.
            status = "UNAVAILABLE"
            note = "残候補に、利用不能と宣言された保存先の資料が含まれるため、存在を断定せず未検証として返す"
        extra = self._candidates_payload()
        if note:
            extra["note"] = note
        return self._finish(status, **extra)

    def _finish_terminal_candidates(self, status, note=None):
        """Terminal candidate return with the G2 STALE trigger
        (C082-01): any STALE record in the terminal set makes the
        status STALE, including mixed ACTIVE/STALE sets."""
        if any(r["state"] == "STALE" for r in self.candidates):
            return self._finish_candidates(
                "STALE",
                note="残候補に所在参照が古い（STALE）資料が含まれるため、現行有効と断定しない")
        return self._finish_candidates(status, note=note)

    def _advance(self):
        if self.result is not None:
            return self.result
        if not self.candidates:
            return self._finish(
                "NOT_FOUND",
                searched_scope="index",
                note="有効な検索範囲（索引）を照合した結果、候補は0件で、索引では特定できない（存在しないとは限らない）")
        if all(r["state"] == "STALE" for r in self.candidates):
            return self._finish_candidates(
                "STALE",
                note="残った候補はすべて所在参照が古い（STALE）ため、現行有効と断定しない")
        if len(self.candidates) == 1:
            if self.candidates[0]["state"] == "STALE":
                return self._finish_candidates(
                    "STALE",
                    note="残った候補は所在参照が古い（STALE）ため、現行有効と断定しない")
            if self.unavailable_sources and self._unavailable_hit():
                # review R03 F05(B): the one identified record sits in a
                # source declared unavailable -- present it as
                # unverified (UNAVAILABLE), never as FOUND.
                return self._finish_candidates(
                    "UNAVAILABLE",
                    note="特定した資料の保存先が利用不能と宣言されているため、現時点では未検証として返す")
            view, cut = return_record(self.candidates[0])
            extra = {}
            if self.relations is not None:
                # LIB-L2: attach the related records (metadata only,
                # each with the link's type and basis) to the FOUND
                # result. The total response cap still applies: this
                # goes through _finish -> enforce_response_cap.
                from relations import related_records
                entries, total = related_records(
                    self.relations, self.index,
                    self.candidates[0]["record_id"])
                extra["related"] = entries
                extra["related_total"] = total
                if total > len(entries):
                    cut = True
            return self._finish("FOUND", record=view, truncated=cut, **extra)
        if self.question_count >= self.rules.max_questions:
            return self._finish_terminal_candidates("AMBIGUOUS")
        question = choose_question(self.candidates, self.rules, self.asked,
                                   trace=self.trace)
        if question is None:
            return self._finish_terminal_candidates("AMBIGUOUS")
        self.pending = question
        self._log({"event": "question", "question_id": self.question_count + 1,
                   "axis": question["axis"], "value": question["value"],
                   "rule_id": question["rule_id"],
                   "rules_version": self.rules.version,
                   "candidate_count": question["candidate_count"]})
        result = enforce_response_cap(
            {"outcome": "COMPLETE", "search_status": None,
             "dialog_state": "QUESTION",
             "status": "QUESTION",
             "question": {
                 "axis": question["axis"], "value": question["value"],
                 "rule_id": question["rule_id"],
                 "text": question_text(question),
                 "explains": question_explanation(question),
                 "splits": question["splits"],
                 "candidate_count": question["candidate_count"]},
             "trace": self.trace})
        if result.get("dialog_state") == "QUESTION" and \
                not isinstance(result.get("question"), dict):
            # review R03 F02 FIX 5, defense in depth: dialog_state QUESTION
            # without a complete question object must never be
            # returned (the CLI dereferences current["question"]).
            # Selection already prevents this; if the cap ever broke
            # the invariant anyway, end AMBIGUOUS with the candidates
            # presented instead of returning a broken QUESTION.
            self.pending = None
            return self._finish_terminal_candidates(
                "AMBIGUOUS",
                note="返却上限内に収まる完全な質問を作れないため、残候補を提示して選択を委ねる")
        return result

    def _sorted_candidates(self):
        return sorted(self.candidates, key=lambda r: r["record_id"])

    def answer(self, response):
        """Apply one answer to the pending question.

        response: "yes" | "no" | "unknown" | {"value": <axis value>}.
        A value answer is accepted only for categorical axes and keeps
        the records whose axis value equals it, plus the records whose
        axis value is UNKNOWN (R01: never excluded for a mismatch).
        """
        if self.result is not None:
            return self.result
        if self.pending is None:
            raise ValueError("no pending question")
        question = self.pending

        # review R58 F058-02: validate the answer's form and compute the
        # narrowed candidate set BEFORE any dialog state changes.
        # An invalid answer is rejected without consuming the
        # session: pending / asked / question_count are updated
        # only once the answer is known to apply, so the caller can
        # answer the same question again with a valid response.
        if isinstance(response, dict) and "value" in response:
            if question["axis"] == "title_term":
                raise ValueError("value answers are for categorical axes only")
            value = response["value"]
            narrowed = [r for r in self.candidates
                        if axis_value(r, question["axis"]) == value
                        or is_unknown_value(axis_value(r, question["axis"]))]
            # review R85 F06 (R07): a value answer is unverified free text
            # until it matches a classification value. The session log
            # and trace record only the answer KIND, never the raw
            # string, so unverified text cannot persist.
            answer_repr = "value"
        elif response == "yes":
            narrowed = [r for r in self.candidates
                        if r["record_id"] in question["_yes_ids"]]
            answer_repr = "yes"
        elif response == "no":
            narrowed = [r for r in self.candidates
                        if r["record_id"] in question["_no_ids"]]
            answer_repr = "no"
        elif response == "unknown":
            narrowed = self.candidates
            answer_repr = "unknown"
        else:
            raise ValueError("answer must be yes/no/unknown or {'value': ...}")

        self.pending = None
        self.asked.add((question["axis"], question["value"]))
        self.question_count += 1
        self.candidates = narrowed

        step = {"axis": question["axis"], "value": question["value"],
                "rule_id": question["rule_id"], "answer": answer_repr,
                "remaining": len(self.candidates)}
        self.trace["steps"].append(step)
        self._log({"event": "answer", "question_id": self.question_count,
                   "answer": answer_repr,
                   "candidate_count": len(self.candidates)})
        return self._advance()

    def run(self, answers):
        """Drive the consultation with a scripted iterable of answers.
        When answers run out while a question is pending, the current
        candidate set is returned as AMBIGUOUS (selection is the
        caller's, per design section 2)."""
        current = self.result if self.result is not None else self._current()
        for response in answers:
            if self.result is not None:
                break
            current = self.answer(response)
        if self.result is None and self.pending is not None:
            return self._finish_terminal_candidates(
                "AMBIGUOUS",
                note="回答列が尽きたため、残候補を提示して選択を委ねる")
        return self.result

    def _current(self):
        if self.pending is not None:
            q = self.pending
            current = enforce_response_cap(
                {"outcome": "COMPLETE", "search_status": None,
                    "dialog_state": "QUESTION",
                    "status": "QUESTION",
                    "question": {"axis": q["axis"], "value": q["value"],
                                 "rule_id": q["rule_id"],
                                 "text": question_text(q),
                                 "explains": question_explanation(q),
                                 "splits": q["splits"],
                                 "candidate_count": q["candidate_count"]},
                    "trace": self.trace})
            if current.get("dialog_state") == "QUESTION" and \
                    not isinstance(current.get("question"), dict):
                # Same invariant guard as _advance (review R03 F02 FIX 5).
                self.pending = None
                return self._finish_terminal_candidates(
                    "AMBIGUOUS",
                    note="返却上限内に収まる完全な質問を作れないため、残候補を提示して選択を委ねる")
            return current
        return self.result
