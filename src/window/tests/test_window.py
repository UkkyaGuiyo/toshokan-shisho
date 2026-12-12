"""Tests for the common window (production form).

Runs against a synthetic store built inside a temp dir: an empty
catalog stamped with the current schema version, plus the two
bundled synthetic source files. No real store is ever touched: the
executor refuses any store whose designated root does not match the
actual root, and any store carrying the lab-copy marker.

Adapted from the window's lab-phase tests to the production build:
the executor takes an explicit designated store root, the CLI
requires --designated-store, and the lab guard test became the
production guard tests (test_12).
"""
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = HERE.parent
PKG_SRC = SRC.parent
sys.path.insert(0, str(SRC))
sys.path.insert(0, str(PKG_SRC / "library" / "phase1"))

import schema_v2  # noqa: E402
import window_contract  # noqa: E402
import window_core  # noqa: E402
import window_executor  # noqa: E402

CODE_DIR = PKG_SRC / "library"
SOURCE_A = HERE / "sources" / "test_source_a.md"
SOURCE_B = HERE / "sources" / "test_source_b.md"


def fingerprint(path):
    data = Path(path).read_bytes()
    return {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def ingest_request(request_id, source, locator, title="Window test A"):
    return {
        "contract_version": "window/0.1",
        "request_id": request_id,
        "operation": "ingest_stored",
        "origin": {
            "requester_chat": "window-test",
            "actor": "operator",
            "origin_kind": "SYSTEM",
            "instruction_id": {"@absence": "NONE"},
            "approval_basis": "Synthetic package test.",
        },
        "target": {
            "source_path": str(source),
            "resource_id": "test/test_source_a.md",
            "locator": locator,
            "expected_source": fingerprint(source),
        },
        "judgment": {
            "canonicality": "B",
            "body_mode": "stored",
            "record_kind": "test_document",
            "kind_rule_id": "LIB-KIND-TEST-001",
            "kind_rule_version": "1",
            "domain": "UNCLASSIFIED",
            "title": title,
            "aliases": [],
            "change_reason": "Package test registration.",
            "provenance": "Synthetic test source; no production meaning.",
        },
        "evidence": {"recipient": "window-test"},
    }


def revise_request(request_id, record_id, expected_revision, source,
                   locator):
    req = ingest_request(request_id, source, locator)
    req["operation"] = "revise_stored"
    req["target"] = {
        "record_id": record_id,
        "expected_revision": expected_revision,
        "source_path": str(source),
        "resource_id": "test/test_source_a.md",
        "locator": locator,
        "expected_source": fingerprint(source),
    }
    req["judgment"] = {
        "change_reason": "Package test revision.",
        "provenance": "Synthetic test revision.",
    }
    return req


def tree_hashes(root):
    out = {}
    root = Path(root)
    if not root.exists():
        return out
    for p in sorted(root.rglob("*")):
        if p.is_file():
            out[str(p.relative_to(root))] = hashlib.sha256(
                p.read_bytes()).hexdigest()
    return out


class WindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="window_test_"))
        cls.store = cls.tmp / "store"
        cls.store.mkdir(parents=True)
        catalog = {
            "schema_version": schema_v2.SCHEMA_CURRENT,
            "snapshot_at": "2030-01-02T00:00:00+00:00",
            "records": [],
        }
        (cls.store / "catalog_v2.json").write_text(
            json.dumps(catalog, ensure_ascii=False, indent=1),
            encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        import shutil
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        self.home = self.tmp / ("home_" + uuid.uuid4().hex[:10])
        self.executor = window_executor.WindowExecutor(
            self.store, CODE_DIR, [str(HERE)], self.store)
        self.core = window_core.WindowCore(
            self.home, self.executor, "window-test")

    def uniq(self):
        return uuid.uuid4().hex[:12]

    def locator(self):
        return "file:///window-test/" + self.uniq() + ".md"

    # 1. submit + run: full ingest path
    def test_01_submit_and_run_ingest(self):
        rid = "req-" + self.uniq()
        loc = self.locator()
        res = self.core.submit(ingest_request(rid, SOURCE_A, loc))
        self.assertEqual(res["outcome"], "ACCEPTED")
        self.assertFalse(res["duplicate"])
        count_before = self.executor.snapshot()["count"]
        out = self.core.run(rid)
        self.assertEqual(out["outcome"], "COMMITTED")
        self.assertEqual(self.executor.snapshot()["count"],
                         count_before + 1)
        self.assertEqual(out["generation"], 1)
        snap = self.executor.snapshot()
        self.assertEqual(snap["sha256"], out["committed_catalog_hash"])
        rec = self.executor.get_record(out["record_id"])
        self.assertIsNotNone(rec)
        self.assertEqual(rec["source"]["locator"], loc)
        st = self.core.status(rid)
        self.assertEqual(st["state"], "COMMITTED")

    # 2. idempotent resubmission
    def test_02_duplicate_submit_and_rerun(self):
        rid = "req-" + self.uniq()
        req = ingest_request(rid, SOURCE_A, self.locator())
        self.core.submit(req)
        before = self.executor.snapshot()["count"]
        out1 = self.core.run(rid)
        self.assertEqual(out1["outcome"], "COMMITTED")
        res2 = self.core.submit(req)
        self.assertEqual(res2["outcome"], "ACCEPTED")
        self.assertTrue(res2["duplicate"])
        out2 = self.core.run(rid)
        self.assertEqual(out2["outcome"], "COMMITTED")
        self.assertTrue(out2.get("already"))
        after = self.executor.snapshot()["count"]
        self.assertEqual(after, before + 1)

    # 3. same id, different content -> CONFLICT
    def test_03_conflict(self):
        rid = "req-" + self.uniq()
        self.core.submit(ingest_request(rid, SOURCE_A, self.locator()))
        changed = ingest_request(rid, SOURCE_A, self.locator(),
                                 title="A different title")
        res = self.core.submit(changed)
        self.assertEqual(res["outcome"], "CONFLICT")

    # 4. different id, same origin -> ALREADY_INGESTED
    def test_04_already_ingested(self):
        loc = self.locator()
        rid1 = "req-" + self.uniq()
        self.core.submit(ingest_request(rid1, SOURCE_A, loc))
        self.assertEqual(self.core.run(rid1)["outcome"], "COMMITTED")
        rid2 = "req-" + self.uniq()
        self.core.submit(ingest_request(rid2, SOURCE_A, loc))
        out = self.core.run(rid2)
        self.assertEqual(out["outcome"], "ALREADY_INGESTED")

    # 5. read-only commands create/change nothing
    def test_05_readonly(self):
        ghost_home = self.tmp / ("ghost_" + self.uniq())
        core = window_core.WindowCore(ghost_home, self.executor,
                                      "window-test")
        self.assertEqual(core.status("req-nope")["outcome"], "NOT_FOUND")
        self.assertEqual(core.result("req-nope")["outcome"], "NOT_FOUND")
        self.assertEqual(core.resume_report("req-nope")["outcome"],
                         "NOT_FOUND")
        self.assertFalse(ghost_home.exists())
        rid = "req-" + self.uniq()
        self.core.submit(ingest_request(rid, SOURCE_A, self.locator()))
        self.core.run(rid)
        before_home = tree_hashes(self.home)
        before_store = tree_hashes(self.store)
        self.core.status(rid)
        self.core.result(rid)
        self.core.resume_report(rid)
        self.assertEqual(tree_hashes(self.home), before_home)
        self.assertEqual(tree_hashes(self.store), before_store)

    # 6. fingerprint mismatch fails before ingest; window stays usable
    def test_06_fingerprint_mismatch(self):
        rid = "req-" + self.uniq()
        req = ingest_request(rid, SOURCE_A, self.locator())
        req["target"]["expected_source"] = {
            "bytes": req["target"]["expected_source"]["bytes"],
            "sha256": "0" * 64,
        }
        self.core.submit(req)
        out = self.core.run(rid)
        self.assertEqual(out["outcome"], "FAILED")
        self.assertEqual(out["code"], "SOURCE_FINGERPRINT_MISMATCH")
        self.assertFalse((self.home / "journal" / "intent.json").exists())
        self.assertFalse((self.home / "INHIBIT.json").exists())
        rid2 = "req-" + self.uniq()
        self.core.submit(ingest_request(rid2, SOURCE_A, self.locator()))
        self.assertEqual(self.core.run(rid2)["outcome"], "COMMITTED")

    # 7. contract rejections
    def test_07_rejections(self):
        base = ingest_request("req-" + self.uniq(), SOURCE_A,
                              self.locator())
        bad = json.loads(json.dumps(base))
        bad["contract_version"] = "window/9.9"
        self.assertEqual(self.core.submit(bad)["code"],
                         "UNSUPPORTED_VERSION")
        bad = json.loads(json.dumps(base))
        bad["extra_field"] = 1
        self.assertEqual(self.core.submit(bad)["code"], "UNKNOWN_FIELD")
        bad = json.loads(json.dumps(base))
        bad["operation"] = "delete"
        self.assertEqual(self.core.submit(bad)["code"],
                         "UNSUPPORTED_IN_PHASE1")
        bad = json.loads(json.dumps(base))
        bad["operation"] = "bogus_op"
        self.assertEqual(self.core.submit(bad)["code"],
                         "UNKNOWN_OPERATION")
        bad = json.loads(json.dumps(base))
        bad["origin"]["instruction_id"] = None
        res = self.core.submit(bad)
        self.assertEqual(res["outcome"], "REJECTED")
        # an actor other than the pinned operator identity is refused
        bad = json.loads(json.dumps(base))
        bad["origin"]["actor"] = "someone-else"
        res = self.core.submit(bad)
        self.assertEqual(res["outcome"], "REJECTED")
        self.assertEqual(res["code"], "BAD_ACTOR")
        # canonical digest is stable for identical content
        twin = ingest_request(base["request_id"], SOURCE_A,
                              base["target"]["locator"])
        d1 = window_contract.request_digest(
            window_contract.validate_request(base))
        d2 = window_contract.request_digest(
            window_contract.validate_request(twin))
        self.assertEqual(d1, d2)

    # 8. crash simulation: unresolved intent blocks; recover resumes
    def test_08_crash_and_recover(self):
        rid = "req-" + self.uniq()
        loc = self.locator()
        res = self.core.submit(ingest_request(rid, SOURCE_A, loc))
        cand = res["candidate_id"]
        # simulate a crash after intent: intent + inhibit + state
        (self.home / "journal").mkdir(parents=True, exist_ok=True)
        intent = {"candidate_id": cand, "request_id": rid,
                  "phase": "COMMIT_UNKNOWN", "base_generation": 0,
                  "prepared_at": "2030-01-04T00:00:00+09:00"}
        (self.home / "journal" / "intent.json").write_text(
            json.dumps(intent), encoding="utf-8")
        (self.home / "INHIBIT.json").write_text(
            json.dumps({"candidate_id": cand, "request_id": rid,
                        "reason": "simulated crash",
                        "since": "2030-01-04T00:00:00+09:00"}),
            encoding="utf-8")
        row_path = self.home / "requests" / (rid + ".json")
        row = json.loads(row_path.read_text(encoding="utf-8"))
        row["state"] = "RECOVERY_REQUIRED"
        row_path.write_text(json.dumps(row), encoding="utf-8")
        # a new execution is blocked
        rid2 = "req-" + self.uniq()
        self.core.submit(ingest_request(rid2, SOURCE_A, self.locator()))
        blocked = self.core.run(rid2)
        self.assertEqual(blocked["outcome"], "BLOCKED")
        self.assertEqual(blocked["code"], "RECOVERY_REQUIRED")
        # officer decision: resume
        out = self.core.recover({"candidate_id": cand,
                                 "action": "resume",
                                 "officer": "test-officer",
                                 "basis": "simulated crash; store checked"})
        self.assertEqual(out["outcome"], "COMMITTED")
        self.assertFalse((self.home / "INHIBIT.json").exists())
        self.assertFalse((self.home / "journal" / "intent.json").exists())
        # and the blocked request now runs
        self.assertEqual(self.core.run(rid2)["outcome"], "COMMITTED")

    # 9. revision flow
    def test_09_revise(self):
        loc = self.locator()
        rid = "req-" + self.uniq()
        self.core.submit(ingest_request(rid, SOURCE_A, loc))
        out = self.core.run(rid)
        record_id = out["record_id"]
        rid2 = "req-" + self.uniq()
        self.core.submit(revise_request(rid2, record_id, 1, SOURCE_B,
                                        loc))
        out2 = self.core.run(rid2)
        self.assertEqual(out2["outcome"], "COMMITTED")
        self.assertEqual(out2["revision"], 2)
        # stale expected revision
        rid3 = "req-" + self.uniq()
        self.core.submit(revise_request(rid3, record_id, 1, SOURCE_A,
                                        loc))
        out3 = self.core.run(rid3)
        self.assertEqual(out3["outcome"], "FAILED")
        self.assertEqual(out3["code"], "REVISION_MISMATCH")
        # no change
        rid4 = "req-" + self.uniq()
        self.core.submit(revise_request(rid4, record_id, 2, SOURCE_B,
                                        loc))
        out4 = self.core.run(rid4)
        self.assertEqual(out4["outcome"], "FAILED")
        self.assertEqual(out4["code"], "NO_CHANGE")

    # 10. result_query operation
    def test_10_result_query(self):
        rid = "req-" + self.uniq()
        self.core.submit(ingest_request(rid, SOURCE_A, self.locator()))
        self.core.run(rid)
        qid = "req-" + self.uniq()
        q = {
            "contract_version": "window/0.1",
            "request_id": qid,
            "operation": "result_query",
            "origin": {
                "requester_chat": "window-test",
                "actor": "operator",
                "origin_kind": "SYSTEM",
                "instruction_id": {"@absence": "NONE"},
                "approval_basis": {"@absence": "NONE"},
            },
            "target": {"target_request_id": rid},
            "judgment": {"@absence": "NONE"},
            "evidence": {"recipient": "window-test"},
        }
        self.core.submit(q)
        out = self.core.run(qid)
        self.assertEqual(out["outcome"], "FOUND_RESULT")
        self.assertEqual(out["target_result"]["outcome"], "COMMITTED")

    # 11. pinned-generation query and continuation
    def test_11_query_continue(self):
        rid = "req-" + self.uniq()
        self.core.submit(ingest_request(rid, SOURCE_A, self.locator()))
        out = self.core.run(rid)
        gen = self.core.current_generation()
        self.assertGreaterEqual(gen, 1)
        q = self.core.query_record(out["record_id"])
        self.assertEqual(q["outcome"], "FOUND")
        self.assertEqual(q["generation"], gen)
        c = self.core.continue_query(
            {"record_id": out["record_id"], "generation": gen})
        self.assertEqual(c["outcome"], "FOUND")
        stale = self.core.continue_query(
            {"record_id": out["record_id"], "generation": gen + 99})
        self.assertEqual(stale["outcome"], "STALE")
        nf = self.core.query_record("01NOPE0000000000000000000")
        self.assertEqual(nf["outcome"], "NOT_FOUND")

    # 12. production guard: the target store must be designated
    def test_12_production_guard(self):
        # designated root does not match the actual root
        other = self.tmp / ("other_" + self.uniq())
        other.mkdir()
        with self.assertRaises(window_executor.ExecutorError) as ctx:
            window_executor.WindowExecutor(self.store, CODE_DIR,
                                           [], other)
        self.assertEqual(ctx.exception.code, "PRODUCTION_GUARD")
        # a store carrying the lab-copy marker is refused
        marked = self.tmp / ("marked_" + self.uniq())
        marked.mkdir()
        (marked / "catalog_v2.json").write_text(
            (self.store / "catalog_v2.json").read_text(encoding="utf-8"),
            encoding="utf-8")
        (marked / "WINDOW_LAB_COPY").write_text("lab copy\n",
                                                encoding="utf-8")
        with self.assertRaises(window_executor.ExecutorError) as ctx:
            window_executor.WindowExecutor(marked, CODE_DIR, [], marked)
        self.assertEqual(ctx.exception.code, "PRODUCTION_GUARD")

    # 13. CLI smoke: submit / run / status / result + exit codes
    def test_13_cli(self):
        cli = SRC / "library_cli.py"
        home = self.tmp / ("clihome_" + self.uniq())
        rid = "req-" + self.uniq()
        req = ingest_request(rid, SOURCE_A, self.locator())
        req_file = self.tmp / ("req_" + self.uniq() + ".json")
        req_file.write_text(json.dumps(req), encoding="utf-8")
        base = [sys.executable, str(cli), "--home", str(home),
                "--store", str(self.store),
                "--designated-store", str(self.store),
                "--code-dir", str(CODE_DIR),
                "--allowed-root", str(HERE)]

        def call(*args):
            proc = subprocess.run(base + list(args), capture_output=True,
                                  text=True, timeout=300)
            return proc.returncode, json.loads(proc.stdout)

        rc, out = call("submit", str(req_file))
        self.assertEqual(rc, 0)
        self.assertEqual(out["outcome"], "ACCEPTED")
        rc, out = call("run", rid)
        self.assertEqual(rc, 0)
        self.assertEqual(out["outcome"], "COMMITTED")
        rc, out = call("status", rid)
        self.assertEqual(rc, 0)
        self.assertEqual(out["state"], "COMMITTED")
        rc, out = call("result", rid)
        self.assertEqual(rc, 0)
        self.assertEqual(out["outcome"], "COMMITTED")
        bad = json.loads(json.dumps(req))
        bad["request_id"] = "req-" + self.uniq()
        bad["contract_version"] = "window/9.9"
        bad_file = self.tmp / ("bad_" + self.uniq() + ".json")
        bad_file.write_text(json.dumps(bad), encoding="utf-8")
        rc, out = call("submit", str(bad_file))
        self.assertEqual(rc, 2)
        self.assertEqual(out["outcome"], "REJECTED")
        # a mismatched designation is an environment error (exit 3)
        proc = subprocess.run(
            [sys.executable, str(cli), "--home", str(home),
             "--store", str(self.store),
             "--designated-store", str(self.tmp),
             "--code-dir", str(CODE_DIR), "status", rid],
            capture_output=True, text=True, timeout=300)
        self.assertEqual(proc.returncode, 3)
        out = json.loads(proc.stdout)
        self.assertEqual(out["outcome"], "ENVIRONMENT_ERROR")


if __name__ == "__main__":
    unittest.main(verbosity=2)
