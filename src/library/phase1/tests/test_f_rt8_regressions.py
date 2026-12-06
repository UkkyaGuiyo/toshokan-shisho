"""F-RT-8 regression tests (pre-submission red-team gate
RE-RECHECK on the F057 gate-fix rounds; report:
rt_scratch/f057/red_team_report_f057_gate_rerecheck.md,
verdict DO NOT PROCEED).

  F-RT-8  (class D/I, minting by burn) the D4 journal
           bound an issuance to (record_id, number) only,
           never to the body the number was issued for.
           A number burned by a refused ingest -- or left
           as a crash gap -- therefore proved nothing about
           a body, yet the ingestor's F-RT-5 adoption check
           accepted number-existence as sufficient, and a
           forged manifest entry at that number became
           adoptable.

The issuer half of the fix (revision_issuance.py):

  * issue(record_id, body_sha256=...) records WHICH body
    the number was issued for in the issue event;
  * issue_binding() / issue_bindings() serve that binding
    from journal-verified replay only;
  * the parameter is optional and the journal field is
    present only when bound, so pre-F-RT-8 journals
    replay unchanged; their issue events are UNBOUND and
    issue_binding() returns None for them -- "not
    proven", never a match. No implicit migration;
  * a malformed body_sha256 is refused BEFORE any
    journal append (ValueError, journal byte-identical),
    and replay treats a malformed binding in a journaled
    event as corruption (StateCorruptedError).

All data is synthetic. The binding tests fail against
the pre-fix issuer (evidence:
phase1/evidence_f057/before_gate_fix3/revision_issuance.py,
SHA-256 b9968d02...): issue() there has no body_sha256
parameter (TypeError) and issue_binding does not exist
(AttributeError). The legacy-shape test passes on both
versions BY DESIGN -- it pins that an unbound issuance
still consumes and counts its number exactly as before.
"""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

import fixtures as fx  # noqa: F401
from revision_issuance import (StateCorruptedError,
                               StoredRevisionIssuer, _event_hash,
                               _replay_journal)

SHA_X = hashlib.sha256(b"body X").hexdigest()
SHA_F = hashlib.sha256(b"FORGED body").hexdigest()


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.issuer = StoredRevisionIssuer(self.dir)

    def _journal_bytes(self):
        return (self.dir
                / "revision_state.journal.jsonl").read_bytes()


class BoundIssuanceTest(_Base):
    def test_bound_issue_records_the_body(self):
        self.assertEqual(
            self.issuer.issue("rec", body_sha256=SHA_X), 1)
        self.assertEqual(
            self.issuer.issue_binding("rec", 1), SHA_X)
        self.assertEqual(
            self.issuer.issue_bindings("rec"), {1: SHA_X})

    def test_binding_survives_restart(self):
        self.issuer.issue("rec", body_sha256=SHA_X)
        other = StoredRevisionIssuer(self.dir)
        self.assertEqual(other.issue_binding("rec", 1), SHA_X)
        self.assertEqual(other.last_issued("rec"), 1)

    def test_bindings_are_per_record_and_per_revision(self):
        self.issuer.issue("rec", body_sha256=SHA_X)
        self.issuer.issue("rec", body_sha256=SHA_F)
        self.issuer.issue("other", body_sha256=SHA_F)
        self.assertEqual(self.issuer.issue_bindings("rec"),
                         {1: SHA_X, 2: SHA_F})
        self.assertEqual(
            self.issuer.issue_binding("other", 1), SHA_F)
        self.assertIsNone(self.issuer.issue_binding("rec", 3))
        self.assertIsNone(
            self.issuer.issue_binding("never-issued", 1))


class UnboundLegacyIssuanceTest(_Base):
    def test_unbound_issue_still_consumes_and_counts(self):
        # Preservation control (passes pre-fix too, BY
        # DESIGN): an issuance without a binding is the
        # legacy shape -- the number is consumed and the
        # counter advances exactly as before F-RT-8.
        self.assertEqual(self.issuer.issue("rec"), 1)
        self.assertEqual(self.issuer.last_issued("rec"), 1)
        self.assertEqual(self.issuer.issue("rec"), 2)

    def test_unbound_issue_has_no_body_proof(self):
        # The F-RT-8 half of the legacy contract: an
        # unbound issuance maps to None in the bindings --
        # "not proven", which adoption consumers must
        # treat as Fail Closed, never as a match.
        self.issuer.issue("rec")
        self.assertIsNone(self.issuer.issue_binding("rec", 1))
        self.assertEqual(self.issuer.issue_bindings("rec"),
                         {1: None})


class BindingInputValidationTest(_Base):
    def test_malformed_binding_refused_before_append(self):
        self.issuer.issue("rec", body_sha256=SHA_X)
        before = self._journal_bytes()
        for bad in ("not-a-hash", "A" * 64, "ab" * 10, "",
                    123, b"x" * 64):
            with self.assertRaises(ValueError):
                self.issuer.issue("rec", body_sha256=bad)
        self.assertEqual(self._journal_bytes(), before)
        self.assertEqual(self.issuer.last_issued("rec"), 1)

    def test_malformed_binding_in_journal_is_corruption(self):
        # Hand-craft a formally hash-chained journal whose
        # issue event carries a malformed body_sha256: the
        # chain verifies, but replay must still refuse --
        # the API could never have written this event.
        # (Replay is exercised directly: a journal-only
        # directory is refused earlier, as partial state,
        # before replay validation is reached.)
        def chain(binding):
            init = {"seq": 0, "type": "init", "prev": None,
                    "registry_id": "crafted-registry"}
            init["hash"] = _event_hash(init)
            issue = {"seq": 1, "type": "issue",
                     "prev": init["hash"], "record_id": "rec",
                     "value": 1}
            if binding is not None:
                issue["body_sha256"] = binding
            issue["hash"] = _event_hash(issue)
            return [json.dumps(e, ensure_ascii=False,
                               sort_keys=True)
                    for e in (init, issue)]

        with self.assertRaises(StateCorruptedError):
            _replay_journal(chain("not-a-hash"), "crafted")
        with self.assertRaises(StateCorruptedError):
            _replay_journal(chain("A" * 64), "crafted")
        # Positive controls: a well-formed binding, and a
        # legacy event with no binding at all, both replay.
        _replay_journal(chain(SHA_X), "crafted")
        _replay_journal(chain(None), "crafted")


if __name__ == "__main__":
    unittest.main()
