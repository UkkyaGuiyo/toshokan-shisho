# The common-window contract (write-request validation).
# NOTE on the contract version: "window/0.1" below is a PROVISIONAL
# placeholder. The formal contract version number is not yet assigned
# (numbering deferred at design-review); 0.1 has NOT been adopted as
# the formal number, and no formal number is created here.
# NOTE on the actor check: a request's origin.actor must name the
# operator identity pinned by the installation (OPERATOR_ACTOR in
# this module). The bundled value is the generic "operator"; an
# installation replaces it with its own operator name.
import re
import json
import hashlib
from copy import deepcopy

ABSENCE_KINDS = ("NONE", "UNKNOWN", "UNVERIFIED")

def is_absence(v):
    if not isinstance(v, dict):
        return False
    keys = list(v.keys())
    return len(keys) == 1 and keys[0] == "@absence" and v["@absence"] in ABSENCE_KINDS

def absence_kind(v):
    if is_absence(v):
        return v["@absence"]
    return None

def make_absence(kind):
    if kind not in ABSENCE_KINDS:
        raise ValueError(f"Invalid absence kind: {kind}")
    return {"@absence": kind}

class ContractError(Exception):
    def __init__(self, code, detail):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")

OPERATOR_ACTOR = "operator"

VERSION_RE = re.compile(r"^window/(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
SUPPORTED_VERSIONS = {"window/0.1"}
OPERATIONS_PHASE1 = {"ingest_stored", "revise_stored", "result_query"}
OPERATIONS_KNOWN_LATER = {"ingest_in_place", "register_locator", "correct", "withdraw", "delete", "orphan_disposition", "revalidate", "route_conversion"}
REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

def _check_keys(d, allowed, where):
    if not isinstance(d, dict):
        raise ContractError("BAD_TYPE", f"{where} must be a dictionary")
    d_keys = set(d.keys())
    for k in d_keys:
        if k not in allowed:
            raise ContractError("UNKNOWN_FIELD", f"Unknown field '{k}' in {where}")
    for k in allowed:
        if k not in d_keys:
            raise ContractError("MISSING_FIELD", f"Missing required field '{k}' in {where}")

def _req_str(d, key, where):
    if not isinstance(d, dict) or key not in d:
        raise ContractError("MISSING_FIELD", f"Missing required field '{key}' in {where}")
    val = d[key]
    if not isinstance(val, str):
        raise ContractError("BAD_TYPE", f"Field '{key}' in {where} must be a string")
    if not val:
        raise ContractError("EMPTY_VALUE", f"Field '{key}' in {where} cannot be empty")
    return val

def _str_or_absence(d, key, allowed_kinds, where):
    if not isinstance(d, dict) or key not in d:
        raise ContractError("MISSING_FIELD", f"Missing required field '{key}' in {where}")
    val = d[key]
    if is_absence(val):
        if val["@absence"] not in allowed_kinds:
            raise ContractError("BAD_ABSENCE_KIND", f"Invalid absence kind in '{key}' for {where}")
        return val
    if isinstance(val, str):
        if not val:
            raise ContractError("EMPTY_VALUE", f"Field '{key}' in {where} cannot be empty")
        return val
    raise ContractError("BAD_TYPE", f"Field '{key}' in {where} must be a string or absence marker")

def _expected_source(value, where):
    if is_absence(value):
        if value["@absence"] != "UNKNOWN":
            raise ContractError("BAD_ABSENCE_KIND", f"Expected source absence kind must be 'UNKNOWN' in {where}")
        return value
    if not isinstance(value, dict):
        raise ContractError("BAD_TYPE", f"Expected source in {where} must be a dict or absence marker")
    _check_keys(value, {"bytes", "sha256"}, where)
    b = value["bytes"]
    if isinstance(b, bool) or not isinstance(b, int) or b < 0:
        raise ContractError("BAD_TYPE", f"Field 'bytes' in {where} must be a non-negative integer")
    s = value["sha256"]
    if not isinstance(s, str) or not SHA256_RE.match(s):
        raise ContractError("BAD_TYPE", f"Field 'sha256' in {where} must be a valid 64-char hex string")
    return value

def validate_request(obj):
    if not isinstance(obj, dict):
        raise ContractError("NOT_AN_OBJECT", "Request root must be a JSON object")
    
    _check_keys(obj, {"contract_version", "request_id", "operation", "origin", "target", "judgment", "evidence"}, "request")
    
    cv = obj["contract_version"]
    if not isinstance(cv, str) or not VERSION_RE.match(cv):
        raise ContractError("BAD_VERSION_FORM", "Invalid contract_version format")
    if cv not in SUPPORTED_VERSIONS:
        raise ContractError("UNSUPPORTED_VERSION", f"Unsupported contract_version: {cv}")
        
    rid = obj["request_id"]
    if not isinstance(rid, str) or not REQUEST_ID_RE.match(rid):
        raise ContractError("BAD_REQUEST_ID", "Invalid request_id format")
        
    op = obj["operation"]
    if not isinstance(op, str):
        raise ContractError("BAD_TYPE", "Operation must be a string")
    if op in OPERATIONS_KNOWN_LATER:
        raise ContractError("UNSUPPORTED_IN_PHASE1", f"Operation '{op}' is not supported in Phase 1")
    if op not in OPERATIONS_PHASE1:
        raise ContractError("UNKNOWN_OPERATION", f"Unknown operation '{op}'")
        
    origin = obj["origin"]
    _check_keys(origin, {"requester_chat", "actor", "origin_kind", "instruction_id", "approval_basis"}, "origin")
    _req_str(origin, "requester_chat", "origin")
    actor = _req_str(origin, "actor", "origin")
    if actor != OPERATOR_ACTOR:
        raise ContractError("BAD_ACTOR", f"Invalid actor: {actor}")
    okind = _req_str(origin, "origin_kind", "origin")
    if okind not in {"HUMAN", "PRECEDENT", "SYSTEM"}:
        raise ContractError("BAD_ORIGIN_KIND", f"Invalid origin_kind: {okind}")
    _str_or_absence(origin, "instruction_id", ABSENCE_KINDS, "origin")
    _str_or_absence(origin, "approval_basis", ABSENCE_KINDS, "origin")
    
    evidence = obj["evidence"]
    _check_keys(evidence, {"recipient"}, "evidence")
    _req_str(evidence, "recipient", "evidence")
    
    _validate_operation_specific(op, obj["target"], obj["judgment"])
    
    return deepcopy(obj)

def canonical_bytes(validated):
    return json.dumps(validated, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")

def request_digest(validated):
    return hashlib.sha256(canonical_bytes(validated)).hexdigest()

__all__ = [
    "ABSENCE_KINDS",
    "ContractError",
    "SUPPORTED_VERSIONS",
    "OPERATIONS_PHASE1",
    "OPERATIONS_KNOWN_LATER",
    "is_absence",
    "absence_kind",
    "make_absence",
    "validate_request",
    "canonical_bytes",
    "request_digest"
]

def _validate_operation_specific(operation, target, judgment):
    """Validate the target and judgment blocks per operation.
    Raise ContractError on any problem; return None on success."""
    if operation == "ingest_stored":
        _check_keys(target, {"source_path", "resource_id", "locator", "expected_source"}, "target")
        _req_str(target, "source_path", "target")
        _req_str(target, "resource_id", "target")
        _req_str(target, "locator", "target")
        _expected_source(target["expected_source"], "target.expected_source")

        _check_keys(judgment, {"canonicality", "body_mode", "record_kind", "kind_rule_id", "kind_rule_version", "domain", "title", "aliases", "change_reason", "provenance"}, "judgment")
        
        canon = judgment.get("canonicality")
        if canon is None or isinstance(canon, bool) or not isinstance(canon, str):
            raise ContractError("BAD_TYPE", "judgment.canonicality must be a string")
        if canon != "B":
            raise ContractError("BAD_CANONICALITY", "judgment.canonicality must be 'B' for ingest_stored")

        bm = judgment.get("body_mode")
        if bm is None or isinstance(bm, bool) or not isinstance(bm, str):
            raise ContractError("BAD_TYPE", "judgment.body_mode must be a string")
        if bm != "stored":
            raise ContractError("BAD_BODY_MODE", "judgment.body_mode must be 'stored'")

        _req_str(judgment, "record_kind", "judgment")
        _str_or_absence(judgment, "kind_rule_id", ("NONE",), "judgment")
        _str_or_absence(judgment, "kind_rule_version", ("NONE",), "judgment")

        if "domain" not in judgment:
            raise ContractError("MISSING_FIELD", "judgment.domain is missing")
        dom = judgment["domain"]
        if dom is None or isinstance(dom, bool) or not isinstance(dom, str):
            raise ContractError("BAD_TYPE", "judgment.domain must be a string")
        if not dom:
            raise ContractError("EMPTY_VALUE", "judgment.domain cannot be empty")

        _req_str(judgment, "title", "judgment")
        
        if "aliases" not in judgment:
            raise ContractError("MISSING_FIELD", "judgment.aliases is missing")
        aliases = judgment["aliases"]
        if not isinstance(aliases, list) or isinstance(aliases, bool):
            raise ContractError("BAD_TYPE", "judgment.aliases must be a list")
        for alias in aliases:
            if not isinstance(alias, str):
                raise ContractError("BAD_TYPE", "judgment.aliases items must be strings")

        _req_str(judgment, "change_reason", "judgment")
        _req_str(judgment, "provenance", "judgment")

    elif operation == "revise_stored":
        _check_keys(target, {"record_id", "expected_revision", "source_path", "resource_id", "locator", "expected_source"}, "target")
        _req_str(target, "record_id", "target")
        
        if "expected_revision" not in target:
            raise ContractError("MISSING_FIELD", "target.expected_revision is missing")
        rev = target["expected_revision"]
        if isinstance(rev, bool) or not isinstance(rev, int) or rev < 1:
            raise ContractError("BAD_TYPE", "target.expected_revision must be an integer >= 1")

        _req_str(target, "source_path", "target")
        _req_str(target, "resource_id", "target")
        _req_str(target, "locator", "target")
        _expected_source(target["expected_source"], "target.expected_source")

        _check_keys(judgment, {"change_reason", "provenance"}, "judgment")
        _req_str(judgment, "change_reason", "judgment")
        _req_str(judgment, "provenance", "judgment")

    elif operation == "result_query":
        _check_keys(target, {"target_request_id"}, "target")
        if "target_request_id" not in target:
            raise ContractError("MISSING_FIELD", "target.target_request_id is missing")
        req_id = target["target_request_id"]
        if not isinstance(req_id, str) or not REQUEST_ID_RE.match(req_id):
            raise ContractError("BAD_REQUEST_ID", "target.target_request_id is invalid")

        if not is_absence(judgment) or absence_kind(judgment) != "NONE":
            raise ContractError("BAD_JUDGMENT", "judgment must be absence of kind 'NONE'")
    return None