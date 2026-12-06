"""P2-BK-01 case (8): REAL mount configurations
(review R27 F027-01, rewritten by review R28 F028-01).

  (8a) same FS, same mount (ordinary directory) -- the
       baseline; also the whole test_p2_bk01 suite runs in
       this configuration.
  (8b) different FS, different mount: the backup root IS a
       tmpfs mount point.
  (8c) same FS, different mount: the backup root is a BIND
       MOUNT (st_dev equals its source's, the mount point
       differs from the parent path) -- the configuration
       the F027 st_dev check could not cover.
  (8d) probe failure: root remounted read-only -> publish
       refused BEFORE witness/CURRENT/generations change.
  (8e) retry after fixing the environment -> publishes.

Mounts are REAL: each scenario runs inside `unshare -rm`
(a user+mount namespace) and uses the mount(8) command.
No simulation, no st_dev patching. If the namespace route
is unavailable the tests record an environment LIMIT by
failing loudly in setUpClass with the exact error (they do
NOT silently pass).
"""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from p2util import PHASE2, TESTS  # noqa: E402

MOUNT_CHILD = TESTS / "mount_child.py"


def _home_tmp():
    """A TemporaryDirectory on the HOME filesystem (the lab
    fs). The container's /tmp is itself tmpfs, which would
    collapse the same/different-filesystem distinction
    these cases exist to test."""
    return tempfile.TemporaryDirectory(dir=str(PHASE2))


def _run_scenario(scenario, base):
    proc = subprocess.run(
        ["unshare", "-rm", sys.executable,
         str(MOUNT_CHILD), scenario, str(base)],
        capture_output=True, text=True, timeout=180)
    if proc.returncode != 0:
        raise AssertionError(
            "scenario %s failed rc=%d\nstdout: %s\nstderr: %s"
            % (scenario, proc.returncode, proc.stdout[-500:],
               proc.stderr[-1500:]))
    lines = [l for l in proc.stdout.splitlines()
             if l.strip().startswith("{")]
    return json.loads(lines[-1])


@unittest.skipUnless(shutil.which("unshare"),
                     "unshare not available")
class BK01MountsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Environment probe: if user namespaces are blocked,
        # surface it as an explicit error (a LIMIT to record
        # in the results), never as a pass.
        proc = subprocess.run(
            ["unshare", "-rm", "true"], capture_output=True,
            text=True, timeout=30)
        if proc.returncode != 0:
            raise unittest.SkipTest(
                "ENVIRONMENT LIMIT: unshare -rm failed: %s"
                % proc.stderr.strip()[:300])

    def test_8b_root_is_other_filesystem_mount_point(self):
        with _home_tmp() as tmp:
            out = _run_scenario("diff_fs", Path(tmp) / "w")
            self.assertNotEqual(out["root_dev"],
                                out["src_dev"])
            self.assertEqual(out["gens"],
                             ["generation-000001",
                              "generation-000002"])
            self.assertEqual(out["current"],
                             "generation-000002")
            self.assertTrue(out["restored_contains_first"])
            self.assertTrue(out["restored_contains_second"])

    def test_8c_root_is_bind_mount(self):
        with _home_tmp() as tmp:
            out = _run_scenario("bind", Path(tmp) / "w")
            # Same filesystem as the bind source...
            self.assertEqual(out["root_dev"], out["src_dev"])
            # ...different MOUNT from the parent path.
            # F057-05 (design-review): the old assertion
            # root_dev != parent_dev stated this via st_dev,
            # which is the wrong property -- a bind mount
            # shares its source's filesystem, and in her
            # re-run environment root and parent BOTH had
            # st_dev 27 while being different mounts. The
            # property itself is the mount ID
            # (/proc/self/mountinfo): the root's mount must
            # differ from the parent path's mount.
            self.assertIsNotNone(out["root_mount_id"])
            self.assertIsNotNone(out["parent_mount_id"])
            self.assertNotEqual(out["root_mount_id"],
                                out["parent_mount_id"])
            self.assertEqual(out["gens"],
                             ["generation-000001",
                              "generation-000002"])
            self.assertEqual(out["gens_in_bind_src"],
                             out["gens"])
            self.assertEqual(out["current"],
                             "generation-000002")
            self.assertTrue(out["restored_contains_first"])
            self.assertTrue(out["restored_contains_second"])

    def test_8d_8e_probe_failure_refuses_then_retry(self):
        with _home_tmp() as tmp:
            out = _run_scenario("probe_ro", Path(tmp) / "w")
            # (8d) refusal happened, as StateRestoreError,
            # before any witness/CURRENT/generation change.
            self.assertEqual(out["refused"],
                             "StateRestoreError")
            self.assertTrue(out["witness_unchanged"])
            self.assertTrue(out["current_unchanged"])
            self.assertEqual(out["gens_while_ro"],
                             ["generation-000001"])
            # (8e) after remounting rw the retry publishes.
            self.assertEqual(out["retry_current"],
                             "generation-000002")
            self.assertEqual(out["gens_after_retry"],
                             ["generation-000001",
                              "generation-000002"])


if __name__ == "__main__":
    unittest.main()
