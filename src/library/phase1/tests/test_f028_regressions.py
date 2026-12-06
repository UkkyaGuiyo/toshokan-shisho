"""F028 regression tests for the design-review audit.

Her new defect, encoded adversarially:

  * F028-01: F027-01's st_dev check answers "same
    device?", but renameability is a property of the
    MOUNT topology: per rename(2), a rename crossing a
    mount point fails with EXDEV even when both paths
    reference the same filesystem (e.g. the backup root
    reached through a bind mount of the same device as
    its parent). st_dev matches, the check passes, the
    witness is updated, the rename fails -- the F027
    wedge again. Her option B is adopted: staging is
    built INSIDE the backup root and publication is a
    same-directory rename (dir_fd-relative), which
    cannot cross a mount point by construction; the
    st_dev check is removed; and a pre-witness probe
    (_probe_backup_rename) refuses only when a rename
    inside the root is unperformable at all.

How the mount configurations are simulated (no real
second mount, faithfully for the property under test):

  * Cross-mount seam: the backup root is designated a
    MOUNT POINT, and os.replace is wrapped so that any
    rename crossing the root's boundary -- exactly one
    of source/destination inside the root -- raises
    EXDEV, while every other rename delegates to the
    real os.replace. That is precisely the bind-mount /
    own-mount shape: in the pre-F028 layout, staging
    sits OUTSIDE the root (in its parent) and the
    generation lands INSIDE it, so the publication
    rename crosses the mount boundary and fails; in
    the F028 layout both endpoints are inside the
    root, on the root's own mount, and the rename is a
    same-directory one (performed dir_fd-relative, so
    the seam does not even see it). Renames that stay
    within one directory tree without crossing the
    root boundary -- e.g. restore's commit staging,
    which renames from a code-created subdirectory of
    the target into the target itself, both on the
    target's mount -- are NOT modelled as crossings,
    because a subdirectory the code creates inside a
    directory is never itself a mount point. In the
    configurations her F028 table lists as "refuse
    before witness" (different FS / different mount;
    same FS / different mount; bind mount), the fixed
    code therefore PUBLISHES SUCCESSFULLY -- the
    stronger satisfaction of the safety property,
    stated as such, not a refusal re-labelled.
  * Probe-failure seam: os.rename is wrapped to always
    raise. The fixed code's probe (and publication
    rename) go through os.rename with dir_fd; the
    pre-F028 code never calls os.rename at all, which is
    what makes these tests non-vacuous against it.

  * F028 residue: staging/probe residue now lives
    INSIDE the root; reporting covers the root-internal
    form (and still the legacy sibling form -- see the
    F026 residue tests, unchanged), and the generation
    scan never mistakes root-internal staging for a
    generation.
"""
import errno
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from revision_issuance import (StateRestoreError as RevRestoreError,
                               StoredRevisionIssuer)
from ulid_issuance import (MonotonicULIDIssuer, StateRestoreError,
                           ULIDRegistry)

_REAL_REPLACE = os.replace


def _mount_crossing_replace(mount_point):
    """An os.replace stand-in modelling `mount_point` as
    a mount point: a rename crossing its boundary (exactly
    one endpoint inside it) raises EXDEV; every other
    rename delegates to the real os.replace."""
    mount_point = Path(mount_point)

    def _inside(path):
        path = Path(path)
        return path == mount_point or \
            mount_point in path.parents

    def fake_replace(src, dst, **kwargs):
        if _inside(src) != _inside(dst):
            raise OSError(errno.EXDEV,
                          "Invalid cross-device link "
                          "(simulated mount-point crossing)")
        return _REAL_REPLACE(src, dst, **kwargs)

    return fake_replace


def _failing_rename(*args, **kwargs):
    raise OSError(errno.EPERM,
                  "Operation not permitted (simulated "
                  "rename-path failure)")


def _read_json(path):
    with Path(path).open(encoding="utf-8") as f:
        return json.load(f)


def _high_water_of(backup_root):
    backup_root = Path(backup_root)
    return backup_root.parent / (
        backup_root.name + ".published-high-water.json")


def _root_entries(root):
    root = Path(root)
    return sorted(e.name for e in root.iterdir()) \
        if root.is_dir() else []


# ------------------------------------------------------------- ULID --

class CrossMountSimulationULIDTest(unittest.TestCase):
    """Her F028 table, ULID issuer: same FS / same mount is
    every unpatched test in this suite; the rows below are
    the mount-crossing configurations, where publication
    now SUCCEEDS (stronger than the table's refusal),
    plus the probe-failure refusal that replaces them."""

    def test_cross_mount_simulation_publishes_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            root = tmp / "backup"
            registry = ULIDRegistry(d)
            issuer = MonotonicULIDIssuer(registry)
            kept = issuer.issue()
            with mock.patch("os.replace",
                            _mount_crossing_replace(root)):
                registry.create_backup(root)
                restored = ULIDRegistry.restore(tmp / "tgt", root)
            self.assertEqual(
                (root / "CURRENT").read_text(encoding="utf-8")
                .strip(), "generation-000001")
            self.assertTrue(restored.contains(kept))
            self.assertEqual(
                [n for n in _root_entries(root)
                 if n.startswith(".backup-")], [])

    def test_cross_mount_simulation_preserves_existing(self):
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
            with mock.patch("os.replace",
                            _mount_crossing_replace(root)):
                registry.create_backup(root)
                restored = ULIDRegistry.restore(tmp / "tgt", root)
            self.assertEqual(
                (root / "CURRENT").read_text(encoding="utf-8")
                .strip(), "generation-000002")
            # The bind-mount row of her table: an existing
            # generation is preserved under the simulation.
            self.assertEqual(
                (root / "generation-000001" / "backup_meta.json")
                .read_bytes(), gen1_meta)
            self.assertTrue(restored.contains(first))
            self.assertTrue(restored.contains(second))

    def test_probe_failure_refuses_before_witness_virgin(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            root = tmp / "backup"
            registry = ULIDRegistry(d)
            issuer = MonotonicULIDIssuer(registry)
            kept = issuer.issue()
            with mock.patch("os.rename", _failing_rename):
                with self.assertRaises(StateRestoreError) as cm:
                    registry.create_backup(root)
            self.assertIn("F028-01", str(cm.exception))
            # Refused BEFORE anything was published: no
            # witness file at all, no CURRENT, no
            # generation, and the root holds no residue
            # (the probe cleans up after itself).
            self.assertFalse(_high_water_of(root).exists())
            self.assertEqual(_root_entries(root), [])
            # Retryable: with renames working, the same
            # destination publishes normally.
            registry.create_backup(root)
            self.assertEqual(
                (root / "CURRENT").read_text(encoding="utf-8")
                .strip(), "generation-000001")
            restored = ULIDRegistry.restore(tmp / "tgt", root)
            self.assertTrue(restored.contains(kept))

    def test_probe_failure_preserves_existing_and_retryable(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            root = tmp / "backup"
            registry = ULIDRegistry(d)
            issuer = MonotonicULIDIssuer(registry)
            first = issuer.issue()
            registry.create_backup(root)      # generation-000001
            second = issuer.issue()
            current_bytes = (root / "CURRENT").read_bytes()
            witness_bytes = _high_water_of(root).read_bytes()
            with mock.patch("os.rename", _failing_rename):
                with self.assertRaises(StateRestoreError):
                    registry.create_backup(root)
            # Witness not updated, CURRENT unchanged, no new
            # generation, no residue left by the probe.
            self.assertEqual(_high_water_of(root).read_bytes(),
                             witness_bytes)
            self.assertEqual((root / "CURRENT").read_bytes(),
                             current_bytes)
            self.assertFalse((root / "generation-000002").exists())
            self.assertEqual(
                [n for n in _root_entries(root)
                 if n.startswith(".backup-")], [])
            restored = ULIDRegistry.restore(tmp / "tgt", root)
            self.assertTrue(restored.contains(first))
            self.assertFalse(restored.contains(second))
            # Retry after refusal publishes normally (her
            # table's final row).
            registry.create_backup(root)
            self.assertEqual(
                (root / "CURRENT").read_text(encoding="utf-8")
                .strip(), "generation-000002")
            restored = ULIDRegistry.restore(tmp / "tgt2", root)
            self.assertTrue(restored.contains(second))


class RootInternalResidueULIDTest(unittest.TestCase):
    """F028 residue scope: staging/probe residue INSIDE
    the root is reported, never deleted, and never
    mistaken for a generation."""

    def test_root_internal_residue_reported_and_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            root = tmp / "backup"
            registry = ULIDRegistry(d)
            issuer = MonotonicULIDIssuer(registry)
            kept = issuer.issue()
            registry.create_backup(root)
            # A crashed publish's staging and a crashed
            # probe, left INSIDE the root (the F028 layout).
            fake_stage = root / ".backup-stage-424242-deadbeef"
            fake_stage.mkdir()
            (fake_stage / "partial.junk").write_text(
                "leftover", encoding="utf-8")
            fake_probe = root / ".backup-probe-999999-cafe"
            fake_probe.mkdir()
            expected = sorted([fake_stage.name, fake_probe.name])
            # restore reports both, restores the published
            # generation (the generation scan ignores them),
            # and deletes neither.
            restored = ULIDRegistry.restore(tmp / "tgt", root)
            self.assertTrue(restored.contains(kept))
            self.assertEqual(restored.backup_residue, expected)
            self.assertTrue(fake_stage.is_dir())
            self.assertTrue(fake_probe.is_dir())
            # create_backup reports both and publishes
            # normally past them.
            issuer.issue()
            registry.create_backup(root)
            self.assertEqual(registry.last_backup_residue,
                             expected)
            self.assertTrue(fake_stage.is_dir())
            self.assertTrue(fake_probe.is_dir())
            self.assertEqual(
                (root / "CURRENT").read_text(encoding="utf-8")
                .strip(), "generation-000002")


class NormalPublicationULIDControlTest(unittest.TestCase):
    """Preservation invariant (passes before and after the
    fix, by design; excluded from the non-vacuity count):
    unpatched, two publications and a restore behave
    exactly as in every earlier round."""

    def test_normal_publication_control(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            root = tmp / "backup"
            registry = ULIDRegistry(d)
            issuer = MonotonicULIDIssuer(registry)
            first = issuer.issue()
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

class CrossMountSimulationRevisionTest(unittest.TestCase):
    """Her F028 table for the revision issuer, mirrored."""

    def test_cross_mount_simulation_publishes_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            root = tmp / "backup"
            issuer = StoredRevisionIssuer(d)
            self.assertEqual(issuer.issue("rec"), 1)
            with mock.patch("os.replace",
                            _mount_crossing_replace(root)):
                issuer.create_backup(root)
                restored = StoredRevisionIssuer.restore(
                    tmp / "tgt", root)
            self.assertEqual(
                (root / "CURRENT").read_text(encoding="utf-8")
                .strip(), "generation-000001")
            self.assertEqual(restored.last_issued("rec"), 1)
            self.assertEqual(
                [n for n in _root_entries(root)
                 if n.startswith(".backup-")], [])

    def test_cross_mount_simulation_preserves_existing(self):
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
            with mock.patch("os.replace",
                            _mount_crossing_replace(root)):
                issuer.create_backup(root)
                restored = StoredRevisionIssuer.restore(
                    tmp / "tgt", root)
            self.assertEqual(
                (root / "CURRENT").read_text(encoding="utf-8")
                .strip(), "generation-000002")
            self.assertEqual(
                (root / "generation-000001" / "backup_meta.json")
                .read_bytes(), gen1_meta)
            self.assertEqual(restored.last_issued("rec"), 2)

    def test_probe_failure_refuses_before_witness_virgin(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            root = tmp / "backup"
            issuer = StoredRevisionIssuer(d)
            self.assertEqual(issuer.issue("rec"), 1)
            with mock.patch("os.rename", _failing_rename):
                with self.assertRaises(RevRestoreError) as cm:
                    issuer.create_backup(root)
            self.assertIn("F028-01", str(cm.exception))
            self.assertFalse(_high_water_of(root).exists())
            self.assertEqual(_root_entries(root), [])
            issuer.create_backup(root)
            self.assertEqual(
                (root / "CURRENT").read_text(encoding="utf-8")
                .strip(), "generation-000001")
            restored = StoredRevisionIssuer.restore(
                tmp / "tgt", root)
            self.assertEqual(restored.last_issued("rec"), 1)

    def test_probe_failure_preserves_existing_and_retryable(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            root = tmp / "backup"
            issuer = StoredRevisionIssuer(d)
            self.assertEqual(issuer.issue("rec"), 1)
            issuer.create_backup(root)        # generation-000001
            self.assertEqual(issuer.issue("rec"), 2)
            current_bytes = (root / "CURRENT").read_bytes()
            witness_bytes = _high_water_of(root).read_bytes()
            with mock.patch("os.rename", _failing_rename):
                with self.assertRaises(RevRestoreError):
                    issuer.create_backup(root)
            self.assertEqual(_high_water_of(root).read_bytes(),
                             witness_bytes)
            self.assertEqual((root / "CURRENT").read_bytes(),
                             current_bytes)
            self.assertFalse((root / "generation-000002").exists())
            self.assertEqual(
                [n for n in _root_entries(root)
                 if n.startswith(".backup-")], [])
            restored = StoredRevisionIssuer.restore(
                tmp / "tgt", root)
            self.assertEqual(restored.last_issued("rec"), 1)
            issuer.create_backup(root)
            self.assertEqual(
                (root / "CURRENT").read_text(encoding="utf-8")
                .strip(), "generation-000002")
            restored = StoredRevisionIssuer.restore(
                tmp / "tgt2", root)
            self.assertEqual(restored.last_issued("rec"), 2)


class RootInternalResidueRevisionTest(unittest.TestCase):
    """F028 residue scope for the revision issuer,
    mirrored."""

    def test_root_internal_residue_reported_and_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            root = tmp / "backup"
            issuer = StoredRevisionIssuer(d)
            self.assertEqual(issuer.issue("rec"), 1)
            issuer.create_backup(root)
            fake_stage = root / ".backup-stage-424242-deadbeef"
            fake_stage.mkdir()
            (fake_stage / "partial.junk").write_text(
                "leftover", encoding="utf-8")
            fake_probe = root / ".backup-probe-999999-cafe"
            fake_probe.mkdir()
            expected = sorted([fake_stage.name, fake_probe.name])
            restored = StoredRevisionIssuer.restore(
                tmp / "tgt", root)
            self.assertEqual(restored.last_issued("rec"), 1)
            self.assertEqual(restored.backup_residue, expected)
            self.assertTrue(fake_stage.is_dir())
            self.assertTrue(fake_probe.is_dir())
            self.assertEqual(issuer.issue("rec"), 2)
            issuer.create_backup(root)
            self.assertEqual(issuer.last_backup_residue,
                             expected)
            self.assertTrue(fake_stage.is_dir())
            self.assertTrue(fake_probe.is_dir())
            self.assertEqual(
                (root / "CURRENT").read_text(encoding="utf-8")
                .strip(), "generation-000002")


class NormalPublicationRevisionControlTest(unittest.TestCase):
    """Preservation invariant, mirrored."""

    def test_normal_publication_control(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            d = tmp / "live"
            root = tmp / "backup"
            issuer = StoredRevisionIssuer(d)
            self.assertEqual(issuer.issue("rec"), 1)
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
