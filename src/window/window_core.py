import fcntl
import hashlib
import json
import os
import uuid
from datetime import datetime
from pathlib import Path
from contextlib import contextmanager

import window_contract
from window_executor import ExecutorError, PRE_INGEST_CODES


def _now():
    return datetime.now().astimezone().isoformat()


def _canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _sha(data: bytes):
    return hashlib.sha256(data).hexdigest()


def _fsync_dir(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic_write_json(path, obj):
    payload = json.dumps(obj, ensure_ascii=False, indent=1).encode("utf-8")
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as f:
        f.write(payload)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    _fsync_dir(path.parent)


def _read_json(path):
    if not Path(path).is_file():
        return None
    return json.loads(Path(path).read_text(encoding="utf-8"))


class WindowCore:
    def __init__(self, home, executor, environment_id):
        self.home = Path(home)
        self.executor = executor
        self.environment_id = environment_id

    def _requests_dir(self):
        return self.home / "requests"

    def _journal_dir(self):
        return self.home / "journal"

    def _generations_dir(self):
        return self.home / "generations"

    def _results_dir(self):
        return self.home / "results"

    def _row_path(self, request_id):
        return self._requests_dir() / f"{request_id}.json"

    def _result_path(self, request_id):
        return self._results_dir() / f"{request_id}.json"

    def _intent_path(self):
        return self._journal_dir() / "intent.json"

    def _inhibit_path(self):
        return self.home / "INHIBIT.json"

    def _pointer_path(self):
        return self._generations_dir() / "current.json"

    def _descriptor_path(self, n):
        return self._generations_dir() / f"gen-{n}.json"

    def _ensure(self):
        self.home.mkdir(parents=True, exist_ok=True)
        self._requests_dir().mkdir(parents=True, exist_ok=True)
        self._journal_dir().mkdir(parents=True, exist_ok=True)
        self._generations_dir().mkdir(parents=True, exist_ok=True)
        self._results_dir().mkdir(parents=True, exist_ok=True)

    @contextmanager
    def _lock(self):
        self._ensure()
        lock_path = self.home / "commit.lock"
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def current_generation(self) -> int:
        pointer = _read_json(self._pointer_path())
        return pointer["generation"] if pointer else 0

    def _descriptor(self, n):
        return _read_json(self._descriptor_path(n))

    def submit(self, request_obj) -> dict:
        try:
            validated = window_contract.validate_request(request_obj)
        except window_contract.ContractError as e:
            return {"outcome": "REJECTED", "code": e.code, "detail": e.detail}

        digest = window_contract.request_digest(validated)
        rid = validated["request_id"]

        self._ensure()
        path = self._row_path(rid)

        existing = _read_json(path)
        if existing is not None:
            if existing["canonical_sha256"] == digest:
                return {
                    "outcome": "ACCEPTED",
                    "duplicate": True,
                    "request_id": rid,
                    "candidate_id": existing["candidate_id"],
                    "state": existing["state"],
                    "reference": rid,
                }
            else:
                return {
                    "outcome": "CONFLICT",
                    "request_id": rid,
                    "detail": "same request_id with different content; the original request and its recipient are kept",
                }

        candidate_id = "cand_" + uuid.uuid4().hex[:26]
        snap = self.executor.snapshot()
        state = "BLOCKED" if _read_json(self._inhibit_path()) is not None else "ACCEPTED"

        row = {
            "request_id": rid,
            "environment_id": self.environment_id,
            "candidate_id": candidate_id,
            "canonical_sha256": digest,
            "request": validated,
            "state": state,
            "enqueue_catalog_hash": snap["sha256"],
            "received_at": _now(),
            "result": None,
        }
        payload = json.dumps(row, ensure_ascii=False, indent=1).encode("utf-8")

        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
            with os.fdopen(fd, "wb") as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
        except FileExistsError:
            existing = _read_json(path)
            if existing is not None:
                if existing["canonical_sha256"] == digest:
                    return {
                        "outcome": "ACCEPTED",
                        "duplicate": True,
                        "request_id": rid,
                        "candidate_id": existing["candidate_id"],
                        "state": existing["state"],
                        "reference": rid,
                    }
                else:
                    return {
                        "outcome": "CONFLICT",
                        "request_id": rid,
                        "detail": "same request_id with different content; the original request and its recipient are kept",
                    }
            raise

        _fsync_dir(self._requests_dir())
        return {
            "outcome": "ACCEPTED",
            "duplicate": False,
            "request_id": rid,
            "candidate_id": candidate_id,
            "state": state,
            "reference": rid,
        }

    def _finalize_commit(self, row, outcome):
        base = self.current_generation()
        gen = base + 1
        descriptor = {
            "generation": gen,
            "parent": base,
            "catalog_sha256": outcome["catalog_sha256_after"],
            "records": outcome["records_after"],
            "candidate_id": row["candidate_id"],
            "request_id": row["request_id"],
            "committed_at": _now()
        }
        descriptor["descriptor_sha256"] = _sha(_canonical(descriptor))
        _atomic_write_json(self._descriptor_path(gen), descriptor)
        _atomic_write_json(self._pointer_path(), {
            "generation": gen,
            "descriptor_sha256": descriptor["descriptor_sha256"]
        })
        result = {
            "request_id": row["request_id"],
            "candidate_id": row["candidate_id"],
            "outcome": "COMMITTED",
            "record_id": outcome["record_id"],
            "revision": outcome["revision"],
            "committed_catalog_hash": outcome["catalog_sha256_after"],
            "generation": gen,
            "finished_at": _now()
        }
        _atomic_write_json(self._result_path(row["request_id"]), result)
        row["state"] = "COMMITTED"
        row["result"] = result
        _atomic_write_json(self._row_path(row["request_id"]), row)
        intent = self._intent_path()
        if intent.exists():
            intent.unlink()
        return result

    def run(self, request_id):
        with self._lock():
            if _read_json(self._inhibit_path()) is not None:
                return {
                    "outcome": "BLOCKED",
                    "code": "RECOVERY_REQUIRED",
                    "request_id": request_id,
                    "detail": "an unresolved intent requires recovery before any new execution"
                }
            row = _read_json(self._row_path(request_id))
            if row is None:
                return {"outcome": "NOT_FOUND", "request_id": request_id}
            if row["state"] == "COMMITTED":
                res = _read_json(self._result_path(request_id))
                if res is not None:
                    out = dict(res)
                    out["already"] = True
                    return out
                else:
                    return {"outcome": "UNKNOWN", "request_id": request_id}
            req = row["request"]
            op = req["operation"]
            if op == "result_query":
                target_id = req["target"]["target_request_id"]
                trow = _read_json(self._row_path(target_id))
                if trow is None:
                    result = {"outcome": "NOT_FOUND", "target_request_id": target_id}
                else:
                    tres = _read_json(self._result_path(target_id))
                    if tres is not None:
                        result = {
                            "outcome": "FOUND_RESULT",
                            "target_request_id": target_id,
                            "target_result": tres
                        }
                    else:
                        result = {
                            "outcome": "UNKNOWN",
                            "target_request_id": target_id,
                            "target_state": trow["state"]
                        }
                result["request_id"] = request_id
                result["candidate_id"] = row["candidate_id"]
                result["finished_at"] = _now()
                _atomic_write_json(self._result_path(request_id), result)
                row["state"] = "COMMITTED"
                row["result"] = result
                _atomic_write_json(self._row_path(request_id), row)
                return result
            intent = {
                "candidate_id": row["candidate_id"],
                "request_id": request_id,
                "phase": "PREPARED",
                "base_generation": self.current_generation(),
                "prepared_at": _now()
            }
            _atomic_write_json(self._intent_path(), intent)
            try:
                outcome = (
                    self.executor.execute_ingest(req)
                    if op == "ingest_stored"
                    else self.executor.execute_revise(req)
                )
            except ExecutorError as e:
                if e.code in PRE_INGEST_CODES:
                    if self._intent_path().exists():
                        self._intent_path().unlink()
                    if e.code == "ALREADY_INGESTED":
                        result = {
                            "outcome": "ALREADY_INGESTED",
                            "request_id": request_id,
                            "candidate_id": row["candidate_id"],
                            "detail": e.detail,
                            "finished_at": _now()
                        }
                        _atomic_write_json(self._result_path(request_id), result)
                        row["state"] = "COMMITTED"
                        row["result"] = result
                        _atomic_write_json(self._row_path(request_id), row)
                        return result
                    row["state"] = "FAILED"
                    result = {
                        "outcome": "FAILED",
                        "code": e.code,
                        "detail": e.detail,
                        "request_id": request_id,
                        "candidate_id": row["candidate_id"],
                        "finished_at": _now()
                    }
                    _atomic_write_json(self._result_path(request_id), result)
                    row["result"] = result
                    _atomic_write_json(self._row_path(request_id), row)
                    return result
                intent["phase"] = "COMMIT_UNKNOWN"
                intent["reason"] = e.code + ": " + e.detail
                _atomic_write_json(self._intent_path(), intent)
                _atomic_write_json(self._inhibit_path(), {
                    "candidate_id": row["candidate_id"],
                    "request_id": request_id,
                    "reason": intent["reason"],
                    "since": _now()
                })
                row["state"] = "RECOVERY_REQUIRED"
                _atomic_write_json(self._row_path(request_id), row)
                return {
                    "outcome": "RECOVERY_REQUIRED",
                    "code": e.code,
                    "detail": e.detail,
                    "request_id": request_id
                }
            except Exception as e:
                intent["phase"] = "COMMIT_UNKNOWN"
                intent["reason"] = "UNEXPECTED: " + repr(e)
                _atomic_write_json(self._intent_path(), intent)
                _atomic_write_json(self._inhibit_path(), {
                    "candidate_id": row["candidate_id"],
                    "request_id": request_id,
                    "reason": intent["reason"],
                    "since": _now()
                })
                row["state"] = "RECOVERY_REQUIRED"
                _atomic_write_json(self._row_path(request_id), row)
                return {
                    "outcome": "RECOVERY_REQUIRED",
                    "code": "UNEXPECTED",
                    "detail": repr(e),
                    "request_id": request_id
                }
            return self._finalize_commit(row, outcome)

    def recover(self, decision):
        if not isinstance(decision, dict):
            return {"outcome": "REJECTED", "code": "BAD_DECISION"}
        for key in ("candidate_id", "action", "officer", "basis"):
            if decision.get(key) in (None, ""):
                return {"outcome": "REJECTED", "code": "BAD_DECISION", "detail": key}
        if decision["action"] not in ("resume", "report_only"):
            return {"outcome": "REJECTED", "code": "BAD_DECISION", "detail": "action"}
        
        do_resume = False
        rid = None
        
        with self._lock():
            intent = _read_json(self._intent_path())
            if intent is None:
                return {"outcome": "NOT_FOUND", "code": "NO_UNRESOLVED_INTENT"}
            if intent["candidate_id"] != decision["candidate_id"]:
                return {"outcome": "REJECTED", "code": "CANDIDATE_MISMATCH"}
            rid = intent["request_id"]
            row = _read_json(self._row_path(rid))
            if row is None:
                return {"outcome": "NOT_FOUND", "code": "ROW_MISSING"}
            
            record = {
                "candidate_id": decision["candidate_id"],
                "request_id": rid,
                "action": decision["action"],
                "officer": decision["officer"],
                "basis": decision["basis"],
                "decided_at": _now()
            }
            
            if decision["action"] == "report_only":
                _atomic_write_json(self.home / "recovery_report.json", record)
                return {"outcome": "REPORTED", **record}
            
            if self._inhibit_path().exists():
                self._inhibit_path().unlink()
            _atomic_write_json(self.home / "recovery_decisions.json", record)
            row["state"] = "ACCEPTED"
            _atomic_write_json(self._row_path(rid), row)
            
            if self._intent_path().exists():
                self._intent_path().unlink()
            
            do_resume = True

        if do_resume and rid is not None:
            return self.run(rid)
        return {"outcome": "REJECTED", "code": "BAD_DECISION"}

    def status(self, request_id):
        row = _read_json(self._row_path(request_id))
        if row is None:
            return {"outcome": "NOT_FOUND", "request_id": request_id}
        return {
            "outcome": "FOUND",
            "request_id": request_id,
            "candidate_id": row["candidate_id"],
            "state": row["state"],
            "canonical_sha256": row["canonical_sha256"],
            "enqueue_catalog_hash": row["enqueue_catalog_hash"],
            "received_at": row["received_at"]
        }

    def result(self, request_id):
        res = _read_json(self._result_path(request_id))
        if res is None:
            return {"outcome": "NOT_FOUND", "request_id": request_id}
        out = dict(res)
        out["outcome"] = res.get("outcome", "UNKNOWN")
        return out

    def resume_report(self, request_id):
        row = _read_json(self._row_path(request_id))
        if row is None:
            return {"outcome": "NOT_FOUND", "request_id": request_id}
        res = _read_json(self._result_path(request_id))
        if res is not None:
            return {"outcome": "COMPLETE", "request_id": request_id, "result": res}
        return {"outcome": "PENDING", "request_id": request_id, "state": row["state"]}

    def query_record(self, record_id):
        gen = self.current_generation()
        if gen == 0:
            return {"outcome": "UNAVAILABLE", "record_id": record_id}
        desc = self._descriptor(gen)
        if desc is None:
            return {"outcome": "UNAVAILABLE", "record_id": record_id}
        if _sha(_canonical({k: v for k, v in desc.items() if k != "descriptor_sha256"})) != desc.get("descriptor_sha256"):
            return {"outcome": "UNAVAILABLE", "record_id": record_id, "detail": "descriptor hash mismatch"}
        live = self.executor.snapshot()
        stale = live["sha256"] != desc["catalog_sha256"]
        if stale:
            return {"outcome": "STALE", "record_id": record_id, "generation": gen, "detail": "the live catalog no longer matches the published generation descriptor"}
        rec = self.executor.get_record(record_id)
        if rec is None:
            return {"outcome": "NOT_FOUND", "record_id": record_id, "generation": gen}
        return {"outcome": "FOUND", "record_id": record_id, "generation": gen, "record": rec}

    def continue_query(self, token):
        if not isinstance(token, dict) or "record_id" not in token or "generation" not in token:
            return {"outcome": "UNAVAILABLE", "detail": "bad continuation token"}
        if token["generation"] != self.current_generation():
            return {"outcome": "STALE", "record_id": token["record_id"], "generation": token["generation"]}
        return self.query_record(token["record_id"])

__all__ = ["WindowCore"]
