"""F029 regression tests: the backup root is bound to its
registry (pre-submission red-team finding, fixed before the
F028 pack was ever sent).

The break, encoded adversarially:

  * _verify_current_witness proves that CURRENT, the
    high-water witness and the published generation's meta
    agree WITH EACH OTHER, but nothing compared them
    against the registry doing the publishing. Registry A
    publishes generation 1 into a root; registry B (a
    different state directory and anchor) calls
    create_backup on the SAME root and succeeds silently:
    the witness is overwritten to name B at generation 2,
    A's generation 1 is orphaned, restore(root) into a
    fresh destination then yields B's registry, and A
    publishing again flips the witness back at generation
    3. No error anywhere (red-team harness X, both
    issuers).

The fix: _publish_generation_locked runs
_check_backup_root_binding() as its first act -- before
the rename probe and before any witness/CURRENT write.
A witness or a CURRENT generation naming a different
registry_id refuses the publish with StateRestoreError,
destination untouched; a virgin root binds to its first
publisher; the owner publishes on normally.

Non-vacuity: the refusal tests fail against the pre-fix
code (the foreign publish succeeds there); the own-root
and restore controls are preservation invariants that
must hold before and after.
"""
import json
import tempfile
import unittest
from pathlib import Path

from revision_issuance import (StateRestoreError as RevRestoreError,
                               StoredRevisionIssuer)
from ulid_issuance import (MonotonicULIDIssuer, StateRestoreError,
                           ULIDRegistry)


def _high_water_of(backup_root):
    backup_root = Path(backup_root)
    return backup_root.parent / (
        backup_root.name + ".published-high-water.json")


def _root_entries(root):
    root = Path(root)
    return sorted(e.name for e in root.iterdir()) \
        if root.is_dir() else []


def _root_fingerprint(root):
    """(witness bytes, CURRENT bytes, entry names) -- the
    observable state a refused publish must not change."""
    root = Path(root)
    hw = _high_water_of(root)
    return (hw.read_bytes() if hw.exists() else None,
            (root / "CURRENT").read_bytes()
            if (root / "CURRENT").exists() else None,
            _root_entries(root))


# ------------------------------------------------------------- ULID --

class CrossRegistryRootBindingULIDTest(unittest.TestCase):

    def _two_registries(self, tmp):
        reg_a = ULIDRegistry(tmp / "a-live")
        iss_a = MonotonicULIDIssuer(reg_a)
        reg_b = ULIDRegistry(tmp / "b-live")
        iss_b = MonotonicULIDIssuer(reg_b)
        return reg_a, iss_a, reg_b, iss_b

    def test_cross_registry_publish_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            root = tmp / "backup"
            reg_a, iss_a, reg_b, iss_b = self._two_registries(tmp)
            kept_a = iss_a.issue()
            reg_a.create_backup(root)         # gen1, bound to A
            before = _root_fingerprint(root)
            iss_b.issue()
            with self.assertRaises(StateRestoreError) as cm:
                reg_b.create_backup(root)
            self.assertIn("F029", str(cm.exception))
            # Destination untouched: witness and CURRENT
            # byte-identical, no new generation, no residue.
            self.assertEqual(_root_fingerprint(root), before)
            # The root still restores A's state.
            restored = ULIDRegistry.restore(tmp / "tgt", root)
            self.assertTrue(restored.contains(kept_a))

    def test_owner_still_publishes_after_refusal(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            root = tmp / "backup"
            reg_a, iss_a, reg_b, iss_b = self._two_registries(tmp)
            first = iss_a.issue()
            reg_a.create_backup(root)
            iss_b.issue()
            with self.assertRaises(StateRestoreError):
                reg_b.create_backup(root)
            # A (via a fresh object on A's own directory --
            # same registry_id) publishes generation 2.
            second = iss_a.issue()
            ULIDRegistry(tmp / "a-live").create_backup(root)
            self.assertEqual(
                (root / "CURRENT").read_text(encoding="utf-8")
                .strip(), "generation-000002")
            hw = json.loads(_high_water_of(root)
                            .read_text(encoding="utf-8"))
            self.assertEqual(hw["generation_number"], 2)
            restored = ULIDRegistry.restore(tmp / "tgt", root)
            self.assertTrue(restored.contains(first))
            self.assertTrue(restored.contains(second))

    def test_second_registry_publishes_to_own_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            root_a = tmp / "backup-a"
            root_b = tmp / "backup-b"
            reg_a, iss_a, reg_b, iss_b = self._two_registries(tmp)
            kept_a = iss_a.issue()
            kept_b = iss_b.issue()
            reg_a.create_backup(root_a)
            reg_b.create_backup(root_b)       # B's own root: fine
            self.assertEqual(
                (root_b / "CURRENT").read_text(encoding="utf-8")
                .strip(), "generation-000001")
            restored_b = ULIDRegistry.restore(tmp / "tgt-b", root_b)
            self.assertTrue(restored_b.contains(kept_b))
            self.assertFalse(restored_b.contains(kept_a))
            restored_a = ULIDRegistry.restore(tmp / "tgt-a", root_a)
            self.assertTrue(restored_a.contains(kept_a))


# ---------------------------------------------------------- revision --

class CrossRegistryRootBindingRevisionTest(unittest.TestCase):

    def test_cross_registry_publish_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            root = tmp / "backup"
            iss_a = StoredRevisionIssuer(tmp / "a-live")
            iss_b = StoredRevisionIssuer(tmp / "b-live")
            self.assertEqual(iss_a.issue("rec"), 1)
            iss_a.create_backup(root)         # gen1, bound to A
            before = _root_fingerprint(root)
            self.assertEqual(iss_b.issue("rec"), 1)
            with self.assertRaises(RevRestoreError) as cm:
                iss_b.create_backup(root)
            self.assertIn("F029", str(cm.exception))
            self.assertEqual(_root_fingerprint(root), before)
            restored = StoredRevisionIssuer.restore(tmp / "tgt", root)
            self.assertEqual(restored.last_issued("rec"), 1)

    def test_owner_still_publishes_after_refusal(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            root = tmp / "backup"
            iss_a = StoredRevisionIssuer(tmp / "a-live")
            iss_b = StoredRevisionIssuer(tmp / "b-live")
            self.assertEqual(iss_a.issue("rec"), 1)
            iss_a.create_backup(root)
            self.assertEqual(iss_b.issue("rec"), 1)
            with self.assertRaises(RevRestoreError):
                iss_b.create_backup(root)
            self.assertEqual(iss_a.issue("rec"), 2)
            StoredRevisionIssuer(tmp / "a-live").create_backup(root)
            self.assertEqual(
                (root / "CURRENT").read_text(encoding="utf-8")
                .strip(), "generation-000002")
            hw = json.loads(_high_water_of(root)
                            .read_text(encoding="utf-8"))
            self.assertEqual(hw["generation_number"], 2)
            restored = StoredRevisionIssuer.restore(tmp / "tgt", root)
            self.assertEqual(restored.last_issued("rec"), 2)

    def test_second_registry_publishes_to_own_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            root_a = tmp / "backup-a"
            root_b = tmp / "backup-b"
            iss_a = StoredRevisionIssuer(tmp / "a-live")
            iss_b = StoredRevisionIssuer(tmp / "b-live")
            self.assertEqual(iss_a.issue("rec"), 1)
            self.assertEqual(iss_b.issue("rec"), 1)
            self.assertEqual(iss_b.issue("rec"), 2)
            iss_a.create_backup(root_a)
            iss_b.create_backup(root_b)       # B's own root: fine
            self.assertEqual(
                (root_b / "CURRENT").read_text(encoding="utf-8")
                .strip(), "generation-000001")
            restored_b = StoredRevisionIssuer.restore(
                tmp / "tgt-b", root_b)
            self.assertEqual(restored_b.last_issued("rec"), 2)
            restored_a = StoredRevisionIssuer.restore(
                tmp / "tgt-a", root_a)
            self.assertEqual(restored_a.last_issued("rec"), 1)


if __name__ == "__main__":
    unittest.main()
