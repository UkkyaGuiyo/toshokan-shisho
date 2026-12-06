"""F031 regression tests for the pre-submission red-team
gate on the F030 bundle (findings F-RT-1 and F-RT-2, both
issuers; gate report: evidence_f031/gate/
red_team_report_f030_gate.md).

  * F-RT-2 (substantive): _publish_generation_locked
    re-read and fully validated the staged set, but
    DISCARDED the result and wrote the high-water witness
    from the caller's meta argument. Swapping the staged
    bytes between the staged writes and the staged re-read
    (a non-protocol writer inside the root during
    publication) therefore published claims that did not
    match the published bytes: (a) a created_at-only swap
    published the attacker's timestamp silently, the set
    diverging from the publisher's snapshot undetected;
    (b) a full internally-consistent alternate-set swap
    (same registry, same seq, different tip) left the
    witness claiming the original tip over a generation it
    does not describe -- unrestorable, with CURRENT
    pointing at it. The fix: publication claims ONLY what
    it validated -- the witness is derived from the
    VALIDATED staged set's meta, and any divergence of
    the validated staged meta from the publisher's
    intended meta (registry_id, generation/seq,
    journal_tip, created_at, format, kind) refuses the
    publish before the witness update.

  * F-RT-1: _load_published_set leaked raw OSError on two
    seams -- a generation entry vanishing between listdir
    and stat (raw FileNotFoundError), and the generation
    directory replaced by a symlink between the scan and
    its open (raw NotADirectoryError) -- plus the related
    raw FileNotFoundError from the path-based CURRENT
    write when the root's PARENT directory is swapped at
    the witness hook. The substance already failed closed;
    the exception type did not. Every failure on the
    backup load/publish paths now surfaces inside the
    documented taxonomy: StateCorruptedError on the load
    seams, StateRestoreError on the publication sequence
    (staging build, witness write, placement rename,
    CURRENT write).

The swap harnesses mirror the gate's own
(rt_f030_a.py / rt_f030_b.py), adapted to unittest.
"""
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import revision_issuance
import ulid_issuance
from revision_issuance import (StateCorruptedError as RevCorrupted,
                              StateRestoreError as RevRestoreError,
                              StoredRevisionIssuer)
from ulid_issuance import (MonotonicULIDIssuer, StateCorruptedError,
                           StateRestoreError, ULIDRegistry)


class _Side:
    """One issuer, abstracted the way the gate harness
    abstracts it (rt_f030_b.py Ctx)."""

    def __init__(self, key):
        self.key = key
        if key == "ULID":
            self.mod = ulid_issuance
            self.cls = ULIDRegistry
            self.JOURNAL = "ulid_registry.journal.jsonl"
            self.STATE = "ulid_registry.json"
            self.MARKER = "ulid_registry.initialized"
            self.SCE = StateCorruptedError
            self.SRE = StateRestoreError
        else:
            self.mod = revision_issuance
            self.cls = StoredRevisionIssuer
            self.JOURNAL = "revision_state.journal.jsonl"
            self.STATE = "revision_state.json"
            self.MARKER = "revision_state.initialized"
            self.SCE = RevCorrupted
            self.SRE = RevRestoreError
        self.META = "backup_meta.json"
        self.components = (self.JOURNAL, self.STATE,
                           self.MARKER, self.META)

    def make(self, d):
        return self.cls(d)

    def issue(self, reg, tag):
        """Issue once; returns an opaque membership token."""
        if self.key == "ULID":
            return MonotonicULIDIssuer(reg).issue()
        name = "record-%s" % tag
        return (name, reg.issue(name))

    def has(self, restored, token):
        if self.key == "ULID":
            return restored.contains(token)
        name, rev = token
        return restored.last_issued(name) == rev

    def restore(self, target, root):
        return self.cls.restore(target, root)

    @staticmethod
    def high_water(root):
        root = Path(root)
        return root.parent / (
            root.name + ".published-high-water.json")

    @staticmethod
    def published_gen(root):
        root = Path(root)
        name = (root / "CURRENT").read_text(
            encoding="utf-8").strip()
        return root / name


SIDES = (_Side("ULID"), _Side("REV"))


def _swap_patch(side, swap_fn):
    """Patch the module's _safe_read_bytes_at so swap_fn
    runs (once) just before the first STAGED re-read --
    the gate harness's seam for F-RT-2."""
    real_at = side.mod._safe_read_bytes_at
    fired = []

    def wrapper(dir_fd, name, source, max_bytes=None):
        if "staged" in str(source) and not fired:
            fired.append(True)
            swap_fn(dir_fd, real_at)
        return real_at(dir_fd, name, source, max_bytes)

    return mock.patch.object(side.mod, "_safe_read_bytes_at",
                             wrapper)


def _rewrite_staged(dir_fd, comp, data):
    fd = os.open(comp, os.O_WRONLY | os.O_TRUNC,
                 dir_fd=dir_fd)
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)


# ------------------------------------------------------ F-RT-2 --

class StagedMetaSwapTest(unittest.TestCase):
    """F-RT-2: publication claims only what it validated."""

    def _created_at_swap(self, side):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            reg = side.make(tmp / "src" / "reg")
            first = side.issue(reg, "one")
            root = tmp / "root"
            reg.create_backup(root)          # generation 1
            witness_bytes = side.high_water(root).read_bytes()
            current_bytes = (root / "CURRENT").read_bytes()
            second = side.issue(reg, "two")
            marker = "1999-01-01T00:00:00+00:00"

            def swap(dir_fd, real_at):
                for comp in side.components:
                    data = real_at(dir_fd, comp,
                                   "test-probe", None)
                    if comp == side.META:
                        meta = json.loads(data)
                        meta["created_at"] = marker
                        data = json.dumps(meta).encode()
                    _rewrite_staged(dir_fd, comp, data)

            with _swap_patch(side, swap):
                with self.assertRaises(side.SCE):
                    reg.create_backup(root)
            # Nothing published: CURRENT and the witness are
            # byte-identical, no second generation exists,
            # and generation 1 is still current/restorable.
            self.assertEqual((root / "CURRENT").read_bytes(),
                             current_bytes)
            self.assertEqual(
                side.high_water(root).read_bytes(),
                witness_bytes)
            self.assertFalse(
                (root / "generation-000002").exists())
            restored = side.restore(tmp / "tgt", root)
            self.assertTrue(side.has(restored, first))
            self.assertFalse(side.has(restored, second))

    def test_created_at_swap_refused_ulid(self):
        self._created_at_swap(SIDES[0])

    def test_created_at_swap_refused_revision(self):
        self._created_at_swap(SIDES[1])

    def _full_set_swap(self, side):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            base_a = tmp / "a"
            reg = side.make(base_a / "reg")
            side.issue(reg, "seed")
            shutil.copytree(base_a, tmp / "b")
            reg_a = side.make(base_a / "reg")
            reg_b = side.make(tmp / "b" / "reg")
            alpha = side.issue(reg_a, "alpha")
            side.issue(reg_b, "omega")
            root = tmp / "root"
            reg_a.create_backup(root)        # gen1: A@alpha
            root_b = tmp / "rootB"
            reg_b.create_backup(root_b)      # B, same seq
            gen_b = side.published_gen(root_b)
            alt = {n: (gen_b / n).read_bytes()
                   for n in side.components}
            witness_bytes = side.high_water(root).read_bytes()
            current_bytes = (root / "CURRENT").read_bytes()
            two = side.issue(reg_a, "two")   # A advances

            def swap(dir_fd, real_at):
                for comp, data in alt.items():
                    _rewrite_staged(dir_fd, comp, data)

            with _swap_patch(side, swap):
                with self.assertRaises(side.SCE):
                    reg_a.create_backup(root)
            # Nothing published: the root is exactly as it
            # was, and generation 1 still restores A's
            # history (alpha present, two absent).
            self.assertEqual((root / "CURRENT").read_bytes(),
                             current_bytes)
            self.assertEqual(
                side.high_water(root).read_bytes(),
                witness_bytes)
            self.assertFalse(
                (root / "generation-000002").exists())
            restored = side.restore(tmp / "tgt", root)
            self.assertTrue(side.has(restored, alpha))
            self.assertFalse(side.has(restored, two))

    def test_full_set_swap_refused_ulid(self):
        self._full_set_swap(SIDES[0])

    def test_full_set_swap_refused_revision(self):
        self._full_set_swap(SIDES[1])


# ------------------------------------------------------ F-RT-1 --

class LoadScanSeamsTest(unittest.TestCase):
    """F-RT-1: no raw OSError escapes the backup load."""

    def _entry_vanishes(self, side, entry_point):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            reg = side.make(tmp / "src" / "reg")
            side.issue(reg, "one")
            root = tmp / "root"
            reg.create_backup(root)
            gen = side.published_gen(root)
            real_stat = os.stat
            fired = []

            def evil_stat(path, *a, **kw):
                if isinstance(path, str) \
                        and path == gen.name \
                        and kw.get("dir_fd") is not None \
                        and not fired:
                    fired.append(True)
                    shutil.rmtree(gen)
                return real_stat(path, *a, **kw)

            with mock.patch.object(os, "stat", evil_stat):
                with self.assertRaises(side.SCE):
                    if entry_point == "restore":
                        side.restore(tmp / "tgt", root)
                    else:
                        reg.create_backup(root)
            self.assertTrue(fired)

    def test_entry_vanishes_restore_ulid(self):
        self._entry_vanishes(SIDES[0], "restore")

    def test_entry_vanishes_restore_revision(self):
        self._entry_vanishes(SIDES[1], "restore")

    def test_entry_vanishes_publish_ulid(self):
        self._entry_vanishes(SIDES[0], "publish")

    def test_entry_vanishes_publish_revision(self):
        self._entry_vanishes(SIDES[1], "publish")

    def _gen_dir_symlink_swap(self, side, entry_point):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            reg = side.make(tmp / "src" / "reg")
            side.issue(reg, "one")
            root = tmp / "root"
            reg.create_backup(root)
            gen = side.published_gen(root)
            alt_dir = tmp / "altgen"
            shutil.copytree(gen, alt_dir)
            real_open = os.open
            fired = []

            def evil_open(path, flags, mode=0o777, *,
                          dir_fd=None):
                if isinstance(path, str) \
                        and path == gen.name \
                        and flags & os.O_DIRECTORY \
                        and not fired:
                    fired.append(True)
                    shutil.rmtree(gen)
                    os.symlink(alt_dir, gen)
                return real_open(path, flags, mode,
                                 dir_fd=dir_fd)

            with mock.patch.object(os, "open", evil_open):
                with self.assertRaises(side.SCE):
                    if entry_point == "restore":
                        side.restore(tmp / "tgt", root)
                    else:
                        reg.create_backup(root)
            self.assertTrue(fired)
            if entry_point == "restore":
                # The refusal happened before any write:
                # the target holds no restored state.
                self.assertFalse(
                    (tmp / "tgt" / side.STATE).exists())

    def test_gen_dir_symlink_restore_ulid(self):
        self._gen_dir_symlink_swap(SIDES[0], "restore")

    def test_gen_dir_symlink_restore_revision(self):
        self._gen_dir_symlink_swap(SIDES[1], "restore")

    def test_gen_dir_symlink_publish_ulid(self):
        self._gen_dir_symlink_swap(SIDES[0], "publish")

    def test_gen_dir_symlink_publish_revision(self):
        self._gen_dir_symlink_swap(SIDES[1], "publish")


class PublishWriteSeamsTest(unittest.TestCase):
    """F-RT-1: no raw OSError escapes the publish path --
    the path-based CURRENT write under a parent swap."""

    def _parent_swap(self, side):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            reg = side.make(tmp / "src" / "reg")
            side.issue(reg, "one")
            parent = tmp / "parent"
            root = parent / "root"
            reg.create_backup(root)          # generation 1
            side.issue(reg, "two")
            moved = []

            def hook():
                away = tmp / "parent.moved"
                os.rename(parent, away)
                parent.mkdir()
                moved.append(away)

            # Pre-fix this raised a raw FileNotFoundError
            # from the CURRENT write; it must now surface
            # as StateRestoreError.
            with self.assertRaises(side.SRE):
                reg.create_backup(root, _witness_hook=hook)
            # The placement rename went through the held
            # root FD: generation 2 landed in the ORIGINAL
            # tree, and that tree now fails closed (the
            # witness there claims generation 2 while its
            # CURRENT still names generation 1).
            orig_root = moved[0] / "root"
            self.assertTrue(
                (orig_root / "generation-000002").is_dir())
            with self.assertRaises(side.SCE):
                side.restore(tmp / "tgt", orig_root)

    def test_parent_swap_current_write_ulid(self):
        self._parent_swap(SIDES[0])

    def test_parent_swap_current_write_revision(self):
        self._parent_swap(SIDES[1])


if __name__ == "__main__":
    unittest.main()
