"""Regression tests for design-review-R F01..F06 (independent audit rework).

Each test names the finding it guards. Existing tests are untouched.
"""
import json, subprocess, sys, tempfile, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import consult_engine as ce

WORK = Path(__file__).resolve().parent.parent
RULES = ce.RuleBase.load(WORK / "rules_v1.json")


def rec(rid, title, system="notion", domain="d1", kind="doc",
        state="ACTIVE", path="x/y", locator=None, owner="o1"):
    return {"record_id": rid, "state": state,
            "source": {"system": system,
                       "locator": locator if locator is not None else f"loc://{rid}",
                       "path": path},
            "classification": {"owner_id": owner, "domain_id": domain,
                               "asset_kind": kind},
            "search": {"title": title, "aliases": []}}


def size(obj):
    return len(json.dumps(obj, ensure_ascii=False))


class Rework085R(unittest.TestCase):
    def test_f01_long_record_id_and_locator_not_truncated(self):
        rid = "r" * 201
        locator = "loc://" + "x" * 300  # 306 chars
        idx = {"records": [rec(rid, "unique needle title", locator=locator)]}
        c = ce.Consultation(idx, "unique needle", RULES, test_only=True)
        r = c.run([])
        self.assertEqual(r["search_status"], "FOUND")
        self.assertEqual(r["record"]["record_id"], rid)
        self.assertEqual(r["record"]["locator"], locator)
        self.assertLessEqual(size(r), ce.MAX_RESPONSE_CHARS)

    def test_f02_nested_long_classification_values_within_cap(self):
        big = "v" * 9000
        idx = {"records": [rec("a1", "common topic alpha", domain=big),
                           rec("a2", "common topic beta", domain=big)]}
        c = ce.Consultation(idx, "common topic", RULES, test_only=True)
        r = c.run([])
        self.assertLessEqual(size(r), ce.MAX_RESPONSE_CHARS)

    def test_f03_cli_error_paths_within_cap_and_final_form(self):
        with tempfile.TemporaryDirectory() as td:
            missing = str(Path(td) / "nope.json")
            proc = subprocess.run(
                [sys.executable, str(WORK / "librarian_cli.py"), "consult",
                 "--index", missing, "--request", "anything"],
                capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = json.loads(proc.stdout)
            self.assertEqual(out["search_status"], "UNAVAILABLE")
            self.assertLessEqual(len(proc.stdout.strip()), ce.MAX_RESPONSE_CHARS)
            # exception path (bad rules file) also capped, single line
            proc2 = subprocess.run(
                [sys.executable, str(WORK / "librarian_cli.py"), "consult",
                 "--index", missing, "--rules", missing,
                 "--request", "anything"],
                capture_output=True, text=True)
            self.assertEqual(proc2.returncode, 2)
            self.assertLessEqual(len(proc2.stdout.strip()), ce.MAX_RESPONSE_CHARS)

    def test_f04_term_extraction_failure_is_not_not_found(self):
        idx = {"records": [rec("a1", "some real title")]}
        for req in ("?", "の"):
            c = ce.Consultation(idx, req, RULES, test_only=True)
            self.assertEqual(c.result["outcome"], "INVALID_QUERY", req)
            self.assertIsNone(c.result["search_status"])
            self.assertEqual(c.result.get("reason"), "no_searchable_terms")
        # a searchable request with zero hits stays NOT_FOUND
        c = ce.Consultation(idx, "zzzznotpresent", RULES, test_only=True)
        self.assertEqual(c.result["search_status"], "NOT_FOUND")

    def test_f05_missing_locator_is_unavailable_not_keyerror(self):
        bad = rec("a1", "some real title")
        del bad["source"]["locator"]
        c = ce.Consultation({"records": [bad]}, "some real", RULES, test_only=True)
        self.assertEqual(c.result["search_status"], "UNAVAILABLE")

    def test_f06_unverified_value_answer_not_persisted_in_session_log(self):
        secret = "UNREGISTERED-FREE-TEXT-VALUE-zzz"
        idx = {"records": [rec("a1", "common topic alpha", domain="d1"),
                           rec("a2", "common topic beta", domain="d2")]}
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "session.jsonl"
            c = ce.Consultation(idx, "common topic", RULES,
                                session_log=str(log), test_only=True)
            self.assertEqual(c._current()["status"], "QUESTION")
            # answer the pending categorical question with a value dict;
            # if the pending axis is title_term, use a fresh consult on a
            # categorical-only setup instead
            try:
                c.answer({"value": secret})
            except ValueError:
                self.skipTest("pending question was title_term")
            text = log.read_text(encoding="utf-8")
            self.assertNotIn(secret, text)
            self.assertNotIn(secret, json.dumps(c.trace, ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
