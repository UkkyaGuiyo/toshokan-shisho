"""LIB-T13..T18 (design-review-R section 8) + total response cap (C081-03).

Measurement note: sizes are serialized character counts of the whole
response (json, ensure_ascii=False). They are NOT token counts.
"""
import json, sys, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import consult_engine as ce

RULES = ce.RuleBase.load(Path(__file__).resolve().parent.parent / "rules_v1.json")

def rec(rid, title, system="notion", domain="d1", kind="doc", state="ACTIVE", path="x/y"):
    return {"record_id": rid, "state": state,
            "source": {"system": system, "locator": f"loc://{rid}", "path": path},
            "classification": {"owner_id": "o1", "domain_id": domain, "asset_kind": kind},
            "search": {"title": title, "aliases": []}}

def size(obj): return len(json.dumps(obj, ensure_ascii=False))

class BoundedResponse(unittest.TestCase):
    def test_t13_cap_does_not_change_status(self):
        # 50 candidates sharing a term, no answers -> AMBIGUOUS with summary; status unchanged by cap
        idx = {"records": [rec(f"r{i:03}", f"common topic item {i}") for i in range(50)]}
        c = ce.Consultation(idx, "common topic", RULES, test_only=True)
        r = c.run([])
        self.assertEqual(r["search_status"], "AMBIGUOUS")
        self.assertEqual(r.get("candidate_count"), 50)
        self.assertTrue(r.get("truncated"))
        self.assertLessEqual(size(r), ce.MAX_RESPONSE_CHARS)

    def test_t14_long_record_returned_as_excerpt(self):
        idx = {"records": [rec("only", "unique " + "x"*5000)]}
        c = ce.Consultation(idx, "unique", RULES, test_only=True)
        r = c.run([])
        self.assertEqual(r["search_status"], "FOUND")
        self.assertLessEqual(len(r["record"]["title"]), ce.MAX_FIELD_CHARS)
        self.assertTrue(r.get("truncated"))
        self.assertLessEqual(size(r), ce.MAX_RESPONSE_CHARS)

    def test_t15_return_size_not_proportional_to_collection(self):
        sizes = []
        for n in (5, 50, 500):
            idx = {"records": [rec(f"r{i:03}", f"common topic item {i}") for i in range(n)]}
            c = ce.Consultation(idx, "common topic", RULES, test_only=True)
            r = c.run([])
            sizes.append(size(r))
            self.assertLessEqual(size(r), ce.MAX_RESPONSE_CHARS)
        # bounded: largest collection does not produce a proportionally larger response
        self.assertLess(max(sizes), 10 * min(sizes))  # 100x collection growth -> <10x response growth

    def test_t16_trace_and_aux_capped(self):
        big = {"outcome": "COMPLETE", "search_status": "AMBIGUOUS", "status": "AMBIGUOUS",
               "trace": {"seed": {"stage": "term"}, "steps": [{"axis": "a", "value": "v"*300, "answer": "yes"} for _ in range(200)]},
               "candidates": [ {"record_id": f"r{i}", "title": "t"*500} for i in range(100)]}
        out = ce.enforce_response_cap(big)
        self.assertLessEqual(size(out), ce.MAX_RESPONSE_CHARS)
        self.assertEqual(out["search_status"], "AMBIGUOUS")
        self.assertTrue(out["response_capped"])

    def test_t17_no_full_collection_in_response(self):
        idx = {"records": [rec(f"r{i:03}", f"common topic item {i}") for i in range(100)]}
        c = ce.Consultation(idx, "common topic", RULES, test_only=True)
        r = c.run([])
        self.assertLessEqual(len(r.get("candidates", [])), ce.MAX_CANDIDATES_RETURNED)
        self.assertLessEqual(size(r), ce.MAX_RESPONSE_CHARS)

    def test_t18_short_fields_preserved_verbatim(self):
        view, cut = ce.return_record(rec("r1", "short title"))
        self.assertFalse(cut)
        self.assertEqual(view["title"], "short title")
        self.assertEqual(view["record_id"], "r1")
        self.assertEqual(view["state"], "ACTIVE")

if __name__ == "__main__":
    unittest.main()
