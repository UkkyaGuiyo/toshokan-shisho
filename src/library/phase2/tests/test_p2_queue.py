"""P2-Q-01..05: pending-classification queue and exclusion
log (phase2_test_plan_r017.md section 2.5;
pending_classification_queue_spec.md Q-01/Q-02/Q-03,
Q022-01, Q023-02, Q024-01).

Concurrency cases run in REAL child processes against one
queue directory.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from p2util import PHASE2, TS, TS2, run_snippet  # noqa: E402
from pending_queue import (  # noqa: E402
    PendingQueue, QueueCorruptError, QueueHaltError,
    QueueValidationError)

CLEAR = {"result": "CLEAR", "checked_at": TS,
         "basis": "declaration index (metadata only)"}


def _enqueue(q, locator="loc/a"):
    return q.enqueue(locator, TS, "run-1", "NO_SEED_RULE_MATCH",
                     dict(CLEAR), "case-1")


def _drop(**over):
    drop = {"dropped_at": TS2, "dropped_by": "clerk_verification",
            "drop_reason": "TARGET_GONE", "decision_ref": None,
            "basis_ref": None,
            "disappearance_evidence_ref": "evidence/gone-1"}
    drop.update(over)
    return drop


class P2Q01ExclusionTest(unittest.TestCase):
    def test_excluded_goes_to_log_not_queue(self):
        with tempfile.TemporaryDirectory() as tmp:
            q = PendingQueue(tmp)
            q.record_exclusion("loc/x", TS, "decl/1", "run-1",
                               "clerk-a")
            self.assertEqual(q.entries(), [])
            rows = q.exclusion_log_entries()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["locator"], "loc/x")
            # Re-discovery: still EXCLUDED via the log.
            self.assertTrue(q.is_excluded("loc/x"))
            # Enqueueing an EXCLUDED target is refused.
            with self.assertRaises(QueueValidationError):
                q.enqueue("loc/x", TS, "run-1",
                          "NO_SEED_RULE_MATCH",
                          {"result": "EXCLUDED",
                           "checked_at": TS, "basis": "decl/1"},
                          "case-1")

    def test_exclusion_log_write_failure_halts(self):
        with tempfile.TemporaryDirectory() as tmp:
            q = PendingQueue(tmp)
            # Make the log path a directory: appends fail.
            (Path(tmp) / "exclusion_log.jsonl").mkdir()
            with self.assertRaises(QueueHaltError):
                q.record_exclusion("loc/x", TS, "decl/1",
                                   "run-1", "clerk-a")

    def test_unverifiable_halts_before_enqueue(self):
        with tempfile.TemporaryDirectory() as tmp:
            q = PendingQueue(tmp)
            with self.assertRaises(QueueHaltError):
                q.enqueue("loc/u", TS, "run-1",
                          "CANONICALITY_UNVERIFIABLE",
                          {"result": "UNVERIFIABLE",
                           "checked_at": TS, "basis": "none"},
                          "case-9")
            self.assertEqual(q.entries(), [])


class P2Q02DroppedHistoryTest(unittest.TestCase):
    """Each malformed DROPPED transition is refused and the
    entry stays PENDING; only a well-formed drop lands."""

    def _attempt(self, drop):
        with tempfile.TemporaryDirectory() as tmp:
            q = PendingQueue(tmp)
            entry = _enqueue(q)
            try:
                q.drop(entry["queue_id"], drop)
                return "accepted"
            except QueueValidationError:
                # Entry must remain PENDING, not DROPPED.
                after = q.entries()[0]
                assert after["holding_state"] == "PENDING"
                assert after["drop"] is None
                return "refused"

    def test_missing_drop_object(self):
        with tempfile.TemporaryDirectory() as tmp:
            q = PendingQueue(tmp)
            entry = _enqueue(q)
            with self.assertRaises(QueueValidationError):
                q.drop(entry["queue_id"], None)

    def test_vocabulary_outside_reason(self):
        self.assertEqual(
            self._attempt(_drop(drop_reason="WHATEVER")),
            "refused")

    def test_human_without_decision_ref(self):
        self.assertEqual(
            self._attempt(_drop(dropped_by="human",
                                decision_ref=None)),
            "refused")

    def test_target_gone_without_evidence(self):
        self.assertEqual(
            self._attempt(
                _drop(disappearance_evidence_ref=None)),
            "refused")

    def test_out_of_scope_without_basis_ref(self):
        self.assertEqual(
            self._attempt(_drop(
                drop_reason="OUT_OF_SCOPE", basis_ref=None,
                disappearance_evidence_ref=None)),
            "refused")

    def test_valid_drop_accepted_and_kept_as_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            q = PendingQueue(tmp)
            entry = _enqueue(q)
            q.drop(entry["queue_id"], _drop())
            after = q.entries()[0]
            self.assertEqual(after["holding_state"], "DROPPED")
            self.assertIsNotNone(after["drop"])
            # History survives a restart (new instance).
            q2 = PendingQueue(tmp)
            self.assertEqual(q2.entries()[0]["holding_state"],
                             "DROPPED")


class P2Q05OutOfScopeRefsTest(unittest.TestCase):
    """Reference requirements are decided INDEPENDENTLY per
    attribute (Q023-02): decision_ref by dropped_by only,
    basis_ref by drop_reason only."""

    def _attempt(self, drop):
        with tempfile.TemporaryDirectory() as tmp:
            q = PendingQueue(tmp)
            entry = _enqueue(q)
            try:
                q.drop(entry["queue_id"], drop)
                return "accepted"
            except QueueValidationError:
                return "refused"

    def test_matrix(self):
        cases = [
            # (drop overrides, expected)
            (dict(drop_reason="OUT_OF_SCOPE", basis_ref=None,
                  disappearance_evidence_ref=None), "refused"),
            (dict(drop_reason="OUT_OF_SCOPE",
                  basis_ref="scope-doc/1",
                  disappearance_evidence_ref=None),
             "accepted"),
            (dict(dropped_by="human", decision_ref=None),
             "refused"),
            (dict(dropped_by="human", decision_ref="user/1",
                  drop_reason="OUT_OF_SCOPE",
                  basis_ref="scope-doc/1",
                  disappearance_evidence_ref=None),
             "accepted"),
            # clerk + OUT_OF_SCOPE must NOT carry decision_ref
            (dict(drop_reason="OUT_OF_SCOPE",
                  basis_ref="scope-doc/1",
                  decision_ref="user/1",
                  disappearance_evidence_ref=None), "refused"),
            # human + USER_DECISION needs decision_ref but
            # NOT basis_ref
            (dict(dropped_by="human", decision_ref="user/2",
                  drop_reason="USER_DECISION",
                  disappearance_evidence_ref=None),
             "accepted"),
        ]
        for over, expected in cases:
            with self.subTest(over=over):
                self.assertEqual(self._attempt(_drop(**over)),
                                 expected)


CHILD_ENQUEUE = """
import json, sys
sys.path.insert(0, {p2!r})
from pending_queue import PendingQueue
q = PendingQueue(sys.argv[1])
mode = sys.argv[2]
if mode == "distinct":
    for loc in sys.argv[3].split(","):
        q.enqueue(loc, {ts!r}, "run-mp", "NO_SEED_RULE_MATCH",
                  {{"result": "CLEAR", "checked_at": {ts!r},
                    "basis": "meta"}}, "case-mp")
elif mode == "same":
    e = q.enqueue("loc/shared", {ts!r}, "run-mp",
                  "NO_SEED_RULE_MATCH",
                  {{"result": "CLEAR", "checked_at": {ts!r},
                    "basis": "meta"}}, "case-mp")
    print(json.dumps({{"queue_id": e["queue_id"]}}))
print("done")
"""


def _run_mp(code, *args):
    driver = ("import sys\nsys.argv = ['mp'] + %r\n%s"
              % (list(args), code))
    return subprocess.Popen(
        [sys.executable, "-c", driver],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True)


class P2Q03PersistenceConcurrencyTest(unittest.TestCase):
    def test_multi_process_updates_serialize(self):
        with tempfile.TemporaryDirectory() as tmp:
            PendingQueue(tmp)  # initialize once
            code = CHILD_ENQUEUE.format(p2=str(PHASE2), ts=TS)
            procs = []
            for w in range(4):
                locs = ",".join("loc/w%d-%d" % (w, i)
                                for i in range(5))
                procs.append(_run_mp(code, tmp, "distinct",
                                     locs))
            procs.append(_run_mp(code, tmp, "same"))
            procs.append(_run_mp(code, tmp, "same"))
            for p in procs:
                out, err = p.communicate(timeout=120)
                self.assertEqual(p.returncode, 0, err[-800:])
            q = PendingQueue(tmp)
            entries = q.entries()
            locators = [e["locator"] for e in entries
                        if e["holding_state"] == "PENDING"]
            # 20 distinct + exactly ONE shared entry.
            self.assertEqual(len(locators), 21)
            self.assertEqual(locators.count("loc/shared"), 1)
            ids = [e["queue_id"] for e in entries]
            self.assertEqual(len(ids), len(set(ids)))

    def test_write_failure_stops_and_corruption_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            q = PendingQueue(tmp)
            _enqueue(q)
            # Corrupt the queue file: a fresh instance must
            # Fail Closed at startup validation.
            (Path(tmp) / "pending_queue.json").write_text(
                "{not json")
            with self.assertRaises(QueueCorruptError):
                PendingQueue(tmp)

    def test_mid_write_residue_not_mistaken_for_queue(self):
        with tempfile.TemporaryDirectory() as tmp:
            q = PendingQueue(tmp)
            entry = _enqueue(q)
            # A leftover temp file is reported by directory
            # inspection but never parsed as the queue.
            (Path(tmp) / "pending_queue.tmp-dead").write_text(
                "{broken")
            q2 = PendingQueue(tmp)
            self.assertEqual(len(q2.entries()), 1)
            self.assertEqual(q2.entries()[0]["queue_id"],
                             entry["queue_id"])


CHILD_APPEND = """
import sys
sys.path.insert(0, {p2!r})
from pending_queue import PendingQueue
q = PendingQueue(sys.argv[1])
tag, n = sys.argv[2], int(sys.argv[3])
for i in range(n):
    q.record_exclusion("loc/%s-%d" % (tag, i), {ts!r},
                       "decl/mp", "run-mp", tag)
print("done")
"""

CHILD_FIRST_CREATE_FSYNC = """
import json, os, sys
sys.path.insert(0, {p2!r})
import pending_queue as pq
recorded = []
real_fsync = os.fsync
def spy(fd):
    try:
        recorded.append(os.readlink("/proc/self/fd/%d" % fd))
    except OSError:
        recorded.append("?")
    return real_fsync(fd)
os.fsync = spy
q = pq.PendingQueue(sys.argv[1])
recorded.clear()
q.record_exclusion("loc/first", {ts!r}, "decl/1", "run-1",
                   "clerk")
print(json.dumps(recorded))
"""


CHILD_ONE_APPEND = """
import sys
sys.path.insert(0, {p2!r})
from pending_queue import PendingQueue
q = PendingQueue(sys.argv[1])
q.record_exclusion("loc/held", {ts!r}, "decl/held", "run-held",
                   "clerk-held")
print("done")
"""


class P2Q04ExclusionLogConcurrencyTest(unittest.TestCase):
    def test_append_waits_out_ordinary_contention(self):
        # F057-04 (design-review): deterministic
        # contention. The parent holds the queue flock through
        # a SEPARATE open of the lock file while a child calls
        # record_exclusion once. Pre-fix, the child's
        # LOCK_EX|LOCK_NB attempt failed immediately and the
        # append died as QueueHaltError (her environment's
        # 74/76 failure). Post-fix the child waits out the
        # contention and the append lands exactly once.
        import fcntl
        import time
        with tempfile.TemporaryDirectory() as tmp:
            PendingQueue(tmp)
            lock_path = Path(tmp) / "pending_queue.lock"
            holder_fd = os.open(lock_path, os.O_RDWR)
            try:
                fcntl.flock(holder_fd,
                            fcntl.LOCK_EX | fcntl.LOCK_NB)
                code = CHILD_ONE_APPEND.format(p2=str(PHASE2),
                                               ts=TS)
                proc = _run_mp(code, tmp)
                # Give the child time to reach the lock, then
                # keep holding a little longer: the contention
                # window (~1 s) is well inside the bounded
                # retry window (10 s) and far outside a single
                # non-blocking attempt.
                time.sleep(1.0)
                fcntl.flock(holder_fd, fcntl.LOCK_UN)
                out, err = proc.communicate(timeout=60)
            finally:
                os.close(holder_fd)
            self.assertEqual(proc.returncode, 0, err[-800:])
            q = PendingQueue(tmp)
            rows = q.exclusion_log_entries()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["locator"], "loc/held")

    def test_concurrent_appends_no_loss_no_interleave(self):
        with tempfile.TemporaryDirectory() as tmp:
            PendingQueue(tmp)
            code = CHILD_APPEND.format(p2=str(PHASE2), ts=TS)
            procs = [_run_mp(code, tmp, "w%d" % w, 10)
                     for w in range(4)]
            for p in procs:
                out, err = p.communicate(timeout=120)
                self.assertEqual(p.returncode, 0, err[-800:])
            q = PendingQueue(tmp)
            rows = q.exclusion_log_entries()
            self.assertEqual(len(rows), 40)
            locators = {r["locator"] for r in rows}
            self.assertEqual(len(locators), 40)

    def test_first_creation_fsyncs_file_and_parent_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            PendingQueue(tmp)
            code = CHILD_FIRST_CREATE_FSYNC.format(
                p2=str(PHASE2), ts=TS)
            driver = ("import sys\nsys.argv = ['fc', %r]\n%s"
                      % (tmp, code))
            proc = subprocess.run(
                [sys.executable, "-c", driver],
                capture_output=True, text=True, timeout=60)
            self.assertEqual(proc.returncode, 0,
                             proc.stderr[-800:])
            fsynced = json.loads(proc.stdout.strip())
            # The log file itself and its parent directory
            # were both fsynced on first creation (Q022-01).
            self.assertTrue(any(
                p.endswith("exclusion_log.jsonl")
                for p in fsynced), fsynced)
            self.assertTrue(any(
                p.rstrip("/") == tmp.rstrip("/")
                for p in fsynced), fsynced)


if __name__ == "__main__":
    unittest.main()
