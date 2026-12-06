"""C082-01 / C082-02 / C082-04 evidence tests.

C082-01: G2 implementation compatibility -- STALE mixed-set trigger,
QUESTION separated from search status, NOT_FOUND semantics.
C082-02: response-cap completion -- the 8000-char cap fires on every
return path, and references (record_id) survive capping intact.
C082-04: the required visualization renders a session deterministically.
"""
import json, sys, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import consult_engine as ce
import visualize as viz

RULES = ce.RuleBase.load(Path(__file__).resolve().parent.parent / "rules_v1.json")

def rec(rid, title, system="notion", domain="d1", kind="doc", state="ACTIVE", path="x/y"):
    return {"record_id": rid, "state": state,
            "source": {"system": system, "locator": f"loc://{rid}", "path": path},
            "classification": {"owner_id": "o1", "domain_id": domain, "asset_kind": kind},
            "search": {"title": title, "aliases": []}}

def size(obj): return len(json.dumps(obj, ensure_ascii=False))

class C082_01(unittest.TestCase):
    def test_stale_mixed_set_terminal_is_stale(self):
        # Terminal AMBIGUOUS set mixing ACTIVE and STALE -> STALE (G2 trigger).
        idx = {"records": [rec("a1", "common topic alpha", state="ACTIVE"),
                           rec("s1", "common topic beta", state="STALE")]}
        c = ce.Consultation(idx, "common topic", RULES, test_only=True)
        r = c.run([])
        self.assertEqual(r["search_status"], "STALE")
        self.assertEqual(r["candidate_count"], 2)

    def test_stale_single_after_narrowing(self):
        idx = {"records": [rec("s1", "unique staleitem", state="STALE")]}
        c = ce.Consultation(idx, "unique staleitem", RULES, test_only=True)
        r = c.run([])
        self.assertEqual(r["search_status"], "STALE")

    def test_question_is_dialog_state_not_search_status(self):
        idx = {"records": [rec("a1", "common topic alpha", system="notion"),
                           rec("a2", "common topic beta", system="github")]}
        c = ce.Consultation(idx, "common topic", RULES, test_only=True)
        cur = c._current()
        self.assertEqual(cur["dialog_state"], "QUESTION")
        self.assertIsNone(cur["search_status"])
        self.assertIn("question", cur)

    def test_not_found_carries_searched_scope(self):
        idx = {"records": [rec("a1", "something else entirely")]}
        c = ce.Consultation(idx, "zzzznope", RULES, test_only=True)
        r = c.run([])
        self.assertEqual(r["search_status"], "NOT_FOUND")
        self.assertEqual(r.get("searched_scope"), "index")
        self.assertNotIn("record", r)

    def test_unavailable_is_not_not_found(self):
        c = ce.Consultation({"records": "broken"}, "anything", RULES, test_only=True)
        self.assertEqual(c.result["search_status"], "UNAVAILABLE")
        self.assertLessEqual(size(c.result), ce.MAX_RESPONSE_CHARS)

class C082_02(unittest.TestCase):
    def test_cap_fires_on_summary_blowup(self):
        # 500 records with 500 distinct domains: the summary form itself
        # would exceed the cap; the total cap must still hold.
        idx = {"records": [rec(f"r{i:03}", f"common topic item {i}", domain=f"d{i:03}") for i in range(500)]}
        c = ce.Consultation(idx, "common topic", RULES, test_only=True)
        r = c.run([])
        self.assertLessEqual(size(r), ce.MAX_RESPONSE_CHARS)
        self.assertTrue(r.get("response_capped") or r.get("truncated"))
        self.assertEqual(r["candidate_count"], 500)

    def test_cap_preserves_record_id_reference(self):
        big = {"outcome": "COMPLETE", "search_status": "FOUND", "status": "FOUND",
               "record": {"record_id": "rec-keep-me-intact", "title": "t" * 9000,
                          "locator": "l" * 9000},
               "trace": {"seed": {"stage": "exact"}, "steps": [{"x": "y" * 500} for _ in range(50)]}}
        out = ce.enforce_response_cap(big)
        self.assertLessEqual(size(out), ce.MAX_RESPONSE_CHARS)
        self.assertEqual(out["record"]["record_id"], "rec-keep-me-intact")
        self.assertEqual(out["search_status"], "FOUND")

    def test_all_terminal_paths_within_cap(self):
        cases = [
            {"records": [rec(f"r{i:03}", f"common topic item {i}") for i in range(200)]},
            {"records": [rec("only", "unique " + "x" * 5000)]},
            {"records": []},
        ]
        for idx in cases:
            c = ce.Consultation(idx, "common topic", RULES, test_only=True)
            r = c.run([])
            self.assertLessEqual(size(r), ce.MAX_RESPONSE_CHARS)

class C082_04(unittest.TestCase):
    def test_visualization_deterministic_and_self_contained(self):
        events = [
            {"session_id": "s1", "event": "session_start", "rules_version": "v1"},
            {"session_id": "s1", "event": "seed", "stage": "term", "candidate_count": 5},
            {"session_id": "s1", "event": "question", "question_id": 1, "axis": "source.system", "value": "notion", "rule_id": "AX-1"},
            {"session_id": "s1", "event": "answer", "question_id": 1, "answer": "yes", "candidate_count": 2},
            {"session_id": "s1", "event": "result", "result_state": "AMBIGUOUS", "candidate_count": 2},
        ]
        a = viz.render_session_html(events)
        b = viz.render_session_html(events)
        self.assertEqual(a, b)
        self.assertIn("<svg", a)
        self.assertIn("AMBIGUOUS", a)
        stripped = a.replace("http://www.w3.org/2000/svg", "")
        self.assertNotIn("http://", stripped)
        self.assertNotIn("https://", stripped)

if __name__ == "__main__":
    unittest.main()
