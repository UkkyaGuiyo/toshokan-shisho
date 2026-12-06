"""F027 regression tests for the design-review audit,
with three tests CONTRACT CHANGED by the F028 round
(design-review). See the contract-change note below.

Original F027 content:

  * F027-01: if the backup root itself is a mount point on
    a DIFFERENT filesystem than its parent, the publication
    rename (staging directory beside the root -> final
    generation name inside the root) fails with EXDEV --
    and under the F026 order it fails AFTER the high-water
    witness update, leaving the witness claiming a
    generation that does not exist, no CURRENT, and no
    published generation at all: permanently Fail Closed,
    by configuration rather than corruption (her repro,
    both issuers). Her option A was adopted in the F027
    round: the root is created via _mkdir_persisted() and
    the st_dev of the root is compared with the st_dev of
    its parent BEFORE anything is written. A mismatch was
    refused with StateRestoreError, the destination
    byte-identical, and the call retryable.

  * F027-02 is a test-method alignment in
    test_f026_regressions.py (the human-recovery CURRENT
    flip now uses the documented temp-file + fsync +
    rename + root-fsync method itself), not new tests here.

CONTRACT CHANGED (F028-01, design-review): her
re-audit found option A insufficient -- st_dev equality
states device identity, not renameability: per rename(2),
crossing a MOUNT POINT fails with EXDEV even when both
paths reference the same filesystem (bind mount), so the
st_dev check passes exactly the configuration that then
wedges. The F028 round adopts her option B instead:
staging is built INSIDE the backup root and publication
is a same-directory, dir_fd-relative rename, which
cannot cross a mount point by construction; the st_dev
check is REMOVED (it is no longer load-bearing in either
direction), and a pre-witness rename probe in
_publish_generation_locked refuses only when a rename
inside the root is unperformable at all (covered by
tests/test_f028_regressions.py).

Consequences for this file: the differing-st_dev
configuration is no longer refused at either layer -- it
PUBLISHES SUCCESSFULLY, because the publication rename
never leaves the root. That is the stronger satisfaction
of the safety property her F027/F028 tables guard (the
wedge cannot form), NOT a re-labelling of refusal as
success: where her table says "refuse before witness",
the fixed code makes the operation succeed instead, and
refusal survives only for probe failure (F028 tests).
The three refusal tests per issuer are rewritten to the
new contract and renamed accordingly:

  OLD test_cross_filesystem_root_refused_before_any_write
  -> NEW test_differing_st_dev_report_no_longer_refuses
     OLD expectation: StateRestoreError before any write;
     root empty; no witness; restore refuses; retry on a
     same-filesystem report publishes.
     NEW expectation: publication succeeds UNDER the
     differing-st_dev report; generation-000001 is
     published and restores; no residue in either layout.

  OLD test_cross_filesystem_refusal_preserves_existing
  -> NEW test_differing_st_dev_report_publishes_next
     OLD expectation: refusal leaves witness and CURRENT
     byte-identical, no new generation; retry publishes
     generation-000002 afterwards.
     NEW expectation: publication proceeds UNDER the
     report to generation-000002 (witness and CURRENT
     advance normally); generation-000001 is preserved
     byte-identical and the new generation restores.

  OLD test_publish_layer_guard_refuses_on_its_own
  -> NEW test_publish_layer_no_longer_consults_st_dev
     OLD expectation: the publish-layer st_dev guard fires
     on its own when the report is armed after the early
     check passed; refusal precedes the witness update.
     NEW expectation: there is no st_dev guard at either
     layer; arming the report mid-call changes nothing
     and publication succeeds. The publish layer's
     pre-witness protection is now the rename probe
     (test_f028_regressions.py).

The same-filesystem control test is unchanged. The
os.stat wrapper is kept: it still faithfully reports a
root on a different device; the fixed code simply no
longer consults st_dev for the publication decision.
"""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from revision_issuance import StoredRevisionIssuer
from ulid_issuance import MonotonicULIDIssuer, ULIDRegistry


def _read_json(path):
    with Path(path).open(encoding="utf-8") as f:
        return json.load(f)


def _high_water_of(backup_root):
    backup_root = Path(backup_root)
    return backup_root.parent / (
        backup_root.name + ".published-high-water.json")


def _cross_fs_stat(root, armed):
    """An os.stat stand-in simulating a mount-point root.

    Delegates to the real os.stat for every path and every
    field, except that while `armed` (a one-element list)
    holds True, the backup root itself is reported with
    st_dev + 1 -- as if the root were a mount point on
    another filesystem. Descriptor-based stats and all
    other paths pass through untouched. Kept from the F027
    round: the report is still a faithful differing-device
    report; the F028 code no longer consults it.
    """
    real_stat = os.stat
    root_str = os.fspath(root)

    def fake_stat(path, *args, **kwargs):
        result = real_stat(path, *args, **kwargs)
        if not armed[0]:
            return result
        try:
            p = os.fspath(path)
        except TypeError:
            return result
        if p == root_str:
            values = list(result)
            values[2] = result.st_dev + 1  # st_dev field
            return os.stat_result(values)
        return result

    return fake_stat


def _staging_residue(root):
    """Residue in EITHER layout (F028-01): root-internal
    ".backup-stage-*" entries (current) and legacy
    ".<root>.backup-stage-*" siblings (pre-F028)."""
    root = Path(root)
    found = [e.name for e in root.iterdir()
             if e.name.startswith(".backup-stage-")] \
        if root.is_dir() else []
    prefix = ".%s.backup-stage-" % root.name
    found += [e.name for e in root.parent.iterdir()
              if e.name.startswith(prefix)]
    return sorted(found)


# ------------------------------------------------------------- ULID --

class CrossFilesystemULIDTest(unittest.TestCase):
    """F027-01's configuration under the F028 contract, for
    the ULID registry: a differing st_dev report no longer
    refuses anything -- publication succeeds because the
    publication rename never leaves the backup root."""

    def test_differing_st_dev_report_no_longer_refuses(self):
        # CONTRACT CHANGED (F028-01): was
        # test_cross_filesystem_root_refused_before_any_write
        # (F027-01, option A). See the module docstring for
        # the old and new expectations.
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            root = tmp / "backup"
            registry = ULIDRegistry(d)
            issuer = MonotonicULIDIssuer(registry)
            kept = issuer.issue()
            armed = [True]
            with mock.patch("os.stat",
                            _cross_fs_stat(root, armed)):
                registry.create_backup(root)
            # Published normally UNDER the differing-device
            # report: generation-000001, witness, CURRENT,
            # and no residue in either layout.
            self.assertEqual(
                (root / "CURRENT").read_text(encoding="utf-8")
                .strip(), "generation-000001")
            self.assertEqual(
                _read_json(_high_water_of(root))
                ["generation_number"], 1)
            self.assertTrue((root / "generation-000001").is_dir())
            self.assertEqual(_staging_residue(root), [])
            restored = ULIDRegistry.restore(tmp / "tgt", root)
            self.assertTrue(restored.contains(kept))

    def test_differing_st_dev_report_publishes_next(self):
        # CONTRACT CHANGED (F028-01): was
        # test_cross_filesystem_refusal_preserves_existing
        # (F027-01, option A). The refusal is gone; the
        # preservation half of the old contract survives --
        # the existing generation is untouched -- while the
        # publish itself now proceeds under the report.
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            root = tmp / "backup"
            registry = ULIDRegistry(d)
            issuer = MonotonicULIDIssuer(registry)
            first = issuer.issue()
            registry.create_backup(root)      # generation-000001
            gen1_meta = (root / "generation-000001"
                         / "backup_meta.json").read_bytes()
            second = issuer.issue()
            armed = [True]
            with mock.patch("os.stat",
                            _cross_fs_stat(root, armed)):
                registry.create_backup(root)
            # The publish proceeded: witness and CURRENT
            # advanced to generation-000002, generation 1 is
            # preserved byte-identical, no residue.
            self.assertEqual(
                (root / "CURRENT").read_text(encoding="utf-8")
                .strip(), "generation-000002")
            self.assertEqual(
                (root / "generation-000001" / "backup_meta.json")
                .read_bytes(), gen1_meta)
            self.assertEqual(_staging_residue(root), [])
            restored = ULIDRegistry.restore(tmp / "tgt", root)
            self.assertTrue(restored.contains(first))
            self.assertTrue(restored.contains(second))

    def test_publish_layer_no_longer_consults_st_dev(self):
        # CONTRACT CHANGED (F028-01): was
        # test_publish_layer_guard_refuses_on_its_own
        # (F027-01, option A). There is no st_dev guard at
        # either layer any more; arming the report after
        # the staged set is built changes nothing. The
        # publish layer's pre-witness protection is the
        # rename probe -- see test_f028_regressions.py.
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            root = tmp / "backup"
            registry = ULIDRegistry(d)
            issuer = MonotonicULIDIssuer(registry)
            first = issuer.issue()
            registry.create_backup(root)      # generation-000001
            second = issuer.issue()
            armed = [False]

            def arm():
                armed[0] = True

            with mock.patch("os.stat",
                            _cross_fs_stat(root, armed)):
                registry.create_backup(root,
                                       _snapshot_hook=arm)
            self.assertEqual(
                (root / "CURRENT").read_text(encoding="utf-8")
                .strip(), "generation-000002")
            self.assertEqual(_staging_residue(root), [])
            restored = ULIDRegistry.restore(tmp / "tgt", root)
            self.assertTrue(restored.contains(first))
            self.assertTrue(restored.contains(second))

    def test_same_filesystem_publication_unaffected(self):
        """Preservation invariant (unchanged from the F027
        round): with the stat wrapper installed but never
        armed, publication and restore behave exactly as
        without it."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            root = tmp / "backup"
            registry = ULIDRegistry(d)
            issuer = MonotonicULIDIssuer(registry)
            first = issuer.issue()
            armed = [False]
            with mock.patch("os.stat",
                            _cross_fs_stat(root, armed)):
                registry.create_backup(root)
                second = issuer.issue()
                registry.create_backup(root)
            self.assertEqual(
                (root / "CURRENT").read_text(encoding="utf-8")
                .strip(), "generation-000002")
            restored = ULIDRegistry.restore(tmp / "tgt", root)
            self.assertTrue(restored.contains(first))
            self.assertTrue(restored.contains(second))


# ---------------------------------------------------------- revision --

class CrossFilesystemRevisionTest(unittest.TestCase):
    """F027-01's configuration under the F028 contract, for
    the revision issuer, mirrored."""

    def test_differing_st_dev_report_no_longer_refuses(self):
        # CONTRACT CHANGED (F028-01): was
        # test_cross_filesystem_root_refused_before_any_write.
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            root = tmp / "backup"
            issuer = StoredRevisionIssuer(d)
            self.assertEqual(issuer.issue("rec"), 1)
            armed = [True]
            with mock.patch("os.stat",
                            _cross_fs_stat(root, armed)):
                issuer.create_backup(root)
            self.assertEqual(
                (root / "CURRENT").read_text(encoding="utf-8")
                .strip(), "generation-000001")
            self.assertEqual(
                _read_json(_high_water_of(root))
                ["generation_number"], 1)
            self.assertTrue((root / "generation-000001").is_dir())
            self.assertEqual(_staging_residue(root), [])
            restored = StoredRevisionIssuer.restore(
                tmp / "tgt", root)
            self.assertEqual(restored.last_issued("rec"), 1)

    def test_differing_st_dev_report_publishes_next(self):
        # CONTRACT CHANGED (F028-01): was
        # test_cross_filesystem_refusal_preserves_existing.
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            root = tmp / "backup"
            issuer = StoredRevisionIssuer(d)
            self.assertEqual(issuer.issue("rec"), 1)
            issuer.create_backup(root)        # generation-000001
            gen1_meta = (root / "generation-000001"
                         / "backup_meta.json").read_bytes()
            self.assertEqual(issuer.issue("rec"), 2)
            armed = [True]
            with mock.patch("os.stat",
                            _cross_fs_stat(root, armed)):
                issuer.create_backup(root)
            self.assertEqual(
                (root / "CURRENT").read_text(encoding="utf-8")
                .strip(), "generation-000002")
            self.assertEqual(
                (root / "generation-000001" / "backup_meta.json")
                .read_bytes(), gen1_meta)
            self.assertEqual(_staging_residue(root), [])
            restored = StoredRevisionIssuer.restore(
                tmp / "tgt", root)
            self.assertEqual(restored.last_issued("rec"), 2)

    def test_publish_layer_no_longer_consults_st_dev(self):
        # CONTRACT CHANGED (F028-01): was
        # test_publish_layer_guard_refuses_on_its_own.
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            root = tmp / "backup"
            issuer = StoredRevisionIssuer(d)
            self.assertEqual(issuer.issue("rec"), 1)
            issuer.create_backup(root)        # generation-000001
            self.assertEqual(issuer.issue("rec"), 2)
            armed = [False]

            def arm():
                armed[0] = True

            with mock.patch("os.stat",
                            _cross_fs_stat(root, armed)):
                issuer.create_backup(root,
                                       _snapshot_hook=arm)
            self.assertEqual(
                (root / "CURRENT").read_text(encoding="utf-8")
                .strip(), "generation-000002")
            self.assertEqual(_staging_residue(root), [])
            restored = StoredRevisionIssuer.restore(
                tmp / "tgt", root)
            self.assertEqual(restored.last_issued("rec"), 2)

    def test_same_filesystem_publication_unaffected(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            root = tmp / "backup"
            issuer = StoredRevisionIssuer(d)
            self.assertEqual(issuer.issue("rec"), 1)
            armed = [False]
            with mock.patch("os.stat",
                            _cross_fs_stat(root, armed)):
                issuer.create_backup(root)
                self.assertEqual(issuer.issue("rec"), 2)
                issuer.create_backup(root)
            self.assertEqual(
                (root / "CURRENT").read_text(encoding="utf-8")
                .strip(), "generation-000002")
            restored = StoredRevisionIssuer.restore(
                tmp / "tgt", root)
            self.assertEqual(restored.last_issued("rec"), 2)


if __name__ == "__main__":
    unittest.main()
