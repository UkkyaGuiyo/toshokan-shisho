import hashlib
import json
import os
import sys
from datetime import datetime
from pathlib import Path


class ExecutorError(Exception):
    def __init__(self, code, detail):
        super().__init__(f"[{code}] {detail}")
        self.code = code
        self.detail = detail


PRE_INGEST_CODES = {
    "SOURCE_NOT_FOUND",
    "SOURCE_READ_FAILED",
    "SOURCE_FINGERPRINT_MISMATCH",
    "GUARANTEE_UNKNOWN",
    "ALREADY_INGESTED",
    "NOT_FOUND",
    "REVISION_MISMATCH",
    "NO_CHANGE",
    "PRODUCTION_GUARD",
}


class WindowExecutor:
    def __init__(self, store_root, code_dir, allowed_source_roots,
                 designated_store_root):
        # Production form of the lab guard:
        # the target store must be designated explicitly. Omitting
        # designated_store_root is a TypeError at construction; a
        # designation that does not resolve to the actual store root,
        # or a store root carrying the lab-copy marker, is refused
        # with PRODUCTION_GUARD. There is no implicit default target.
        self.store_root = Path(store_root)
        self.code_dir = Path(code_dir)
        self.allowed_source_roots = [Path(r) for r in allowed_source_roots]
        self.catalog_path = self.store_root / "catalog_v2.json"

        if Path(designated_store_root).resolve() != self.store_root.resolve():
            raise ExecutorError(
                "PRODUCTION_GUARD",
                "designated store root does not match the actual store root; refusing",
            )
        if (self.store_root / "WINDOW_LAB_COPY").is_file():
            raise ExecutorError(
                "PRODUCTION_GUARD",
                "store root carries the WINDOW_LAB_COPY marker (a lab copy); refusing",
            )

        p1 = str(self.code_dir / "phase1")
        p2 = str(self.code_dir / "phase2")
        if p2 in sys.path:
            sys.path.remove(p2)
        if p1 in sys.path:
            sys.path.remove(p1)
        sys.path.insert(0, p2)
        sys.path.insert(0, p1)

        import read_consistency
        import revision_issuance
        import schema_v2
        import stored_ingest
        import ulid_issuance

        self._rc = read_consistency
        self._ri = revision_issuance
        self._sv = schema_v2
        self._si = stored_ingest
        self._ui = ulid_issuance

    def _catalog_bytes(self):
        return self.catalog_path.read_bytes()

    def snapshot(self):
        data = self._catalog_bytes()
        index = json.loads(data.decode("utf-8"))
        return {
            "count": len(index["records"]),
            "sha256": hashlib.sha256(data).hexdigest(),
            "records": index["records"],
            "index": index,
        }

    def get_record(self, record_id):
        for rec in self.snapshot()["records"]:
            if rec.get("record_id") == record_id:
                return rec
        return None

    def find_by_locator(self, locator):
        for rec in self.snapshot()["records"]:
            source = rec.get("source", {})
            if isinstance(source, dict) and source.get("locator") == locator:
                return rec
        return None

    def _ingestor(self):
        registry = self._ui.ULIDRegistry(
            self.store_root / "ulid_state",
            anchor_path=self.store_root / "ulid_anchor.json",
        )
        ulid_issuer = self._ui.MonotonicULIDIssuer(registry)
        rev_issuer = self._ri.StoredRevisionIssuer(
            self.store_root / "revision_state",
            anchor_path=self.store_root / "revision_anchor.json",
        )
        ingestor = self._si.StoredIngestor(
            self.store_root / "store",
            revision_issuer=rev_issuer,
            allowed_source_roots=self.allowed_source_roots,
        )
        return (ulid_issuer, ingestor)

    def _domain_provenance(self, declared):
        # Convention (production fix): no domain classification rule
        # reaches the domain axis under taxonomy lib-tax-v1 (every
        # CLASSIFIED domain axis in the catalog is legacy), and the
        # schema refuses a
        # CLASSIFIED axis without a rule_id. As in the production
        # drivers, the axis is therefore left UNCLASSIFIED; the value
        # declared in the window request is preserved here verbatim
        # so the correction is transparent, never silent.
        if declared == "UNCLASSIFIED":
            return ("Domain axis declared UNCLASSIFIED in the window "
                    "request; left UNCLASSIFIED.")
        return ("Domain axis as declared in the window request: "
                f"'{declared}'. No domain classification rule exists "
                "in taxonomy lib-tax-v1, so the axis is left "
                "UNCLASSIFIED per the abstraction-ladder rule (the "
                "production driver convention); the declared value is "
                "preserved in this provenance.")

    def _check_source(self, target):
        src = Path(target["source_path"])
        if not src.is_file():
            raise ExecutorError("SOURCE_NOT_FOUND", str(src))
        exp = target["expected_source"]
        if isinstance(exp, dict) and "@absence" in exp:
            raise ExecutorError("GUARANTEE_UNKNOWN", "expected_source is UNKNOWN")
        read = self._rc.read_hash(src)
        if read.status != "OK":
            raise ExecutorError("SOURCE_READ_FAILED", read.detail)
        nbytes = src.stat().st_size
        if exp["bytes"] != nbytes or exp["sha256"] != read.sha256:
            raise ExecutorError(
                "SOURCE_FINGERPRINT_MISMATCH",
                f"Expected bytes/sha256 do not match source at {src}",
            )
        return (src, nbytes, read.sha256)

    def _fsync_dir(self, path):
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def _write_catalog(self, index):
        payload = json.dumps(index, ensure_ascii=False, indent=1).encode("utf-8")
        tmp = self.catalog_path.with_suffix(".json.tmp")
        with open(tmp, "wb") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.catalog_path)
        self._fsync_dir(str(self.catalog_path.parent))
        return hashlib.sha256(payload).hexdigest()

    def _axis(
        self, axis_id, node_id, rule_id, provenance, taxonomy_version
    ):
        if node_id is None:
            return {
                "axis_id": axis_id,
                "node_id": None,
                "parent_node_id": None,
                "taxonomy_version": taxonomy_version,
                "classification_status": "UNCLASSIFIED",
                "rule_id": None,
                "provenance": provenance,
            }
        else:
            return {
                "axis_id": axis_id,
                "node_id": node_id,
                "parent_node_id": "record",
                "taxonomy_version": taxonomy_version,
                "classification_status": "CLASSIFIED",
                "rule_id": rule_id,
                "provenance": provenance,
            }

    def _adopt_partial(self, ingestor, provenance, src_sha, catalog_ids):
        """Resume adoption (production fix):
        if a previous execution of this same request stored the body
        and then stopped before the catalog write, the store manifest
        holds exactly one record whose provenance and stored hash
        match this request and whose record_id is not yet in the
        catalog. Adopt that record_id instead of issuing a new ULID,
        so the recovery resume completes the SAME record and the
        partially stored body is not orphaned."""
        matches = []
        for rid, entries in ingestor._manifest()["records"].items():
            if rid in catalog_ids:
                continue
            for e in entries:
                if (e.get("provenance") == provenance
                        and e.get("sha256_at_storage") == src_sha):
                    matches.append(rid)
                    break
        if len(matches) == 1:
            return matches[0]
        return None

    def execute_ingest(self, req):
        """req is a validated window request dict with req["target"] and req["judgment"]."""
        target = req["target"]
        judgment = req["judgment"]
        snap = self.snapshot()
        index = snap["index"]
        existing = self.find_by_locator(target["locator"])
        if existing is not None:
            raise ExecutorError("ALREADY_INGESTED", existing["record_id"])
        src, nbytes, src_sha = self._check_source(target)
        ulid_issuer, ingestor = self._ingestor()
        rid = self._adopt_partial(
            ingestor, judgment["provenance"], src_sha,
            {r["record_id"] for r in index["records"]})
        if rid is None:
            rid = ulid_issuer.issue()
        try:
            ing = ingestor.ingest(rid, src, provenance=judgment["provenance"])
        except Exception as exc:
            raise ExecutorError("INGEST_FAILED", str(exc))
        if ing["revision"] != 1 or ing["sha256"] != src_sha:
            raise ExecutorError("INGEST_RESULT_MISMATCH", repr(ing))
        entries = ingestor._manifest()["records"][rid]
        entry = next(e for e in entries if e["revision"] == ing["revision"])
        stored_path = ingestor.storage / entry["stored_name"]
        read = self._rc.read_hash(stored_path)
        if read.status != "OK":
            raise ExecutorError("SOURCE_READ_FAILED", read.detail)
        if not (read.sha256 == src_sha == entry["sha256_at_storage"]):
            raise ExecutorError("THREE_WAY_MISMATCH", "stored copy, source and manifest hashes differ")
        rec = {
            "record_id": rid,
            "source": {
                "system": "local_filesystem",
                "resource_id": target["resource_id"],
                "locator": target["locator"]
            },
            "search": {
                "title": judgment["title"],
                "aliases": judgment["aliases"]
            },
            "state": "ACTIVE",
            "canonicality": "B",
            "body": {
                "mode": "stored",
                "store_locator": str(stored_path),
                "sha256_at_storage": entry["sha256_at_storage"],
                "revision": entry["revision"],
                "stored_at": entry["stored_at"]
            },
            "classification": {
                "axes": {
                    "route": self._axis(
                        "route",
                        "stored",
                        "LIB-INGEST-ROUTE-001",
                        "Ingestion route: stored, executed through the common window wrapping StoredIngestor; route is a mechanical property of the ingestion act.",
                        "lib-tax-v1"
                    ),
                    "record_kind": self._axis(
                        "record_kind",
                        judgment["record_kind"],
                        judgment["kind_rule_id"] if isinstance(judgment["kind_rule_id"], str) else None,
                        judgment["change_reason"],
                        "lib-tax-v1"
                    ),
                    "domain": self._axis(
                        "domain",
                        None,
                        None,
                        self._domain_provenance(judgment["domain"]),
                        "lib-tax-v1"
                    )
                }
            }
        }
        index["records"].append(rec)
        index["snapshot_at"] = datetime.now().astimezone().isoformat()
        kind, problems = self._sv.validate_index(index)
        if problems:
            raise ExecutorError("VALIDATION_FAILED", str(problems))
        locators = [r.get("source", {}).get("locator") for r in index["records"]]
        for loc in locators:
            if loc is not None and locators.count(loc) > 1:
                raise ExecutorError("DUPLICATE_LOCATOR", loc)
        cross = ingestor.cross_check()
        if rid not in cross["active"]:
            raise ExecutorError("CROSS_CHECK_FAILED", rid)
        sha_after = self._write_catalog(index)
        return {
            "outcome": "COMMITTED",
            "record_id": rid,
            "revision": entry["revision"],
            "sha256_at_storage": entry["sha256_at_storage"],
            "stored_at": entry["stored_at"],
            "records_before": snap["count"],
            "records_after": len(index["records"]),
            "catalog_sha256_before": snap["sha256"],
            "catalog_sha256_after": sha_after
        }

    def execute_revise(self, req):
        target = req["target"]; judgment = req["judgment"]
        snap = self.snapshot(); index = snap["index"]
        rec = next((r for r in index["records"] if r["record_id"] == target["record_id"]), None)
        if rec is None: raise ExecutorError("NOT_FOUND", target["record_id"])
        if rec["body"]["revision"] != target["expected_revision"]: raise ExecutorError("REVISION_MISMATCH", f"expected {target['expected_revision']}, current {rec['body']['revision']}")
        src, nbytes, src_sha = self._check_source(target)
        if src_sha == rec["body"]["sha256_at_storage"]: raise ExecutorError("NO_CHANGE", "source identical to the current stored revision")
        _, ingestor = self._ingestor()
        try: ing = ingestor.ingest(target["record_id"], src, provenance=judgment["provenance"])
        except Exception as exc: raise ExecutorError("INGEST_FAILED", str(exc))
        if ing["sha256"] != src_sha: raise ExecutorError("INGEST_RESULT_MISMATCH", repr(ing))
        entry = next(e for e in ingestor._manifest()["records"][target["record_id"]] if e["revision"] == ing["revision"])
        stored_path = ingestor.storage / entry["stored_name"]; read = self._rc.read_hash(stored_path)
        if read.status != "OK": raise ExecutorError("SOURCE_READ_FAILED", read.detail)
        if not (read.sha256 == src_sha == entry["sha256_at_storage"]): raise ExecutorError("THREE_WAY_MISMATCH", "stored copy, source and manifest hashes differ")
        rec["source"] = {"system": "local_filesystem", "resource_id": target["resource_id"], "locator": target["locator"]}
        rec["body"] = {"mode": "stored", "store_locator": str(stored_path), "sha256_at_storage": entry["sha256_at_storage"], "revision": entry["revision"], "stored_at": entry["stored_at"]}
        index["snapshot_at"] = datetime.now().astimezone().isoformat()
        kind, problems = self._sv.validate_index(index)
        if problems: raise ExecutorError("VALIDATION_FAILED", str(problems))
        locs = [r.get("source", {}).get("locator") for r in index["records"] if r.get("source", {}).get("locator") is not None]
        seen = set()
        for loc in locs:
            if loc in seen: raise ExecutorError("DUPLICATE_LOCATOR", loc)
            seen.add(loc)
        cross = ingestor.cross_check()
        if target["record_id"] not in cross["active"]: raise ExecutorError("CROSS_CHECK_FAILED", target["record_id"])
        sha_after = self._write_catalog(index)
        return {"outcome": "COMMITTED", "record_id": target["record_id"], "revision": entry["revision"], "sha256_at_storage": entry["sha256_at_storage"], "stored_at": entry["stored_at"], "records_before": snap["count"], "records_after": len(index["records"]), "catalog_sha256_before": snap["sha256"], "catalog_sha256_after": sha_after}

    def cross_check(self):
        _, ingestor = self._ingestor()
        return ingestor.cross_check()


__all__ = ["ExecutorError", "WindowExecutor", "PRE_INGEST_CODES"]
