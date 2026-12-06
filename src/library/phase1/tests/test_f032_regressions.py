"""F032 regression tests for the pre-submission red-team
gate on the F031 bundle (findings F-RT2-01 and F-RT2-02,
both issuers; gate report: evidence_f032/gate/
red_team_report_f031_gate.md).

  * F-RT2-01 (CRITICAL): the F031 fix compared the
    validated staged meta against the publisher's meta at
    the staged RE-READ, but publication's claims are only
    settled at the CURRENT flip, and the whole window
    validation -> witness -> rename -> CURRENT after the
    re-read was unguarded. Swapping bytes inside that
    window -- in the staging directory at the
    _witness_hook seam, or in the placed generation at
    the _publish_hook seam (the modules' own test seams
    as the deterministic stand-in for a non-protocol
    writer inside the root) -- published attacker bytes
    under a success return: (a) a created_at-only swap
    published the attacker's timestamp, detected nowhere,
    ever (created_at was bound by no witness); (b) a
    full internally-consistent alternate-set swap left
    the witness claiming the validated tip over a
    generation that was unrestorable, with the previous
    generation unreachable via CURRENT; (c) a
    registry_id-only swap reached the same unrestorable
    end state. The fix has two parts: (1) after the
    placement rename -- and after _publish_hook, the
    last seam before the flip -- the placed generation
    is re-read through the safe-read path and compared
    BYTE-FOR-BYTE against the validated staged bytes;
    any divergence refuses the publish with
    StateCorruptedError BEFORE the CURRENT write (the
    publication-side form of the F022-03 invariant: no
    byte a claim describes may change between its
    verification and the claim's completion). (2) The
    high-water witness binds the generation's bytes
    (components_sha256, format
    issuance-backup-high-water/2), verified by
    _load_published_set on every load, so an at-rest
    divergence of a published generation -- created_at
    included -- is detectable everywhere.

  * F-RT2-02 (MEDIUM): raw OSError still escaped at
    _mkdir_persisted on the backup entry seams --
    create_backup with a regular file as a root parent
    component leaked a raw FileExistsError; restore with
    a regular file as a target parent component leaked a
    raw NotADirectoryError (both issuers). The backup
    create/restore entry paths (entry directory
    creation, destination lock acquisition, restore
    target creation) now convert OS failures to
    StateRestoreError, per case.

The swap harnesses mirror the gate's own (rt_f031_a.py
shapes W1/W2/W3/P1/P2 and rt_f031_b.py case B3),
adapted to unittest. Every test in this file is
defect-catching: all 18 fail or error against the
pre-fix (F031-state) modules -- there are no
preservation controls in this file.
"""
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

import revision_issuance
import ulid_issuance
from revision_issuance import (StateCorruptedError as RevCorrupted,
                              StateRestoreError as RevRestoreError,
                              StoredRevisionIssuer)
from ulid_issuance import (MonotonicULIDIssuer, StateCorruptedError,
                           StateRestoreError, ULIDRegistry)

MARKER_TS = "1999-01-01T00:00:00+00:00"


class _Side:
    """One issuer, abstracted the way the gate harness
    abstracts it (rt_f031_a.py Side)."""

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
    def high_water_path(root):
        root = Path(root)
        return root.parent / (
            root.name + ".published-high-water.json")

    def digest_of(self, gen_dir):
        return self.mod._components_digest(
            {n: (Path(gen_dir) / n).read_bytes()
             for n in self.components})


SIDES = (_Side("ULID"), _Side("REV"))


def _rewrite(path, data):
    with open(path, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())


def _staging_dir(root):
    stages = [e for e in os.listdir(root)
              if e.startswith(".backup-stage-")]
    assert len(stages) == 1, stages
    return Path(root) / stages[0]


def _swap_meta(base, side, **fields):
    meta_p = Path(base) / side.META
    meta = json.loads(meta_p.read_bytes())
    meta.update(fields)
    _rewrite(meta_p, json.dumps(meta).encode())


def _two_generations(side, tmp):
    """Registry with generation 1 published and a second
    issuance not yet backed up. Returns (reg, root,
    first, second)."""
    reg = side.make(tmp / "src" / "reg")
    first = side.issue(reg, "one")
    root = tmp / "root"
    reg.create_backup(root)              # generation 1
    second = side.issue(reg, "two")
    return reg, root, first, second


def _alt_set(side, tmp):
    """An internally-consistent alternate set for the same
    registry at the same journal seq but a different tip
    (the gate's full-set swap material): returns
    (reg_a, root, alt_components, alpha, two)."""
    base_a = tmp / "a"
    reg = side.make(base_a / "reg")
    side.issue(reg, "seed")
    shutil.copytree(base_a, tmp / "b")
    reg_a = side.make(base_a / "reg")
    reg_b = side.make(tmp / "b" / "reg")
    alpha = side.issue(reg_a, "alpha")
    side.issue(reg_b, "omega")
    root = tmp / "root"
    reg_a.create_backup(root)            # gen1: A@alpha
    root_b = tmp / "rootB"
    reg_b.create_backup(root_b)          # B, same seq
    gen_b_name = (root_b / "CURRENT").read_text(
        encoding="utf-8").strip()
    alt = {n: (root_b / gen_b_name / n).read_bytes()
           for n in side.components}
    two = side.issue(reg_a, "two")       # A advances
    return reg_a, root, alt, alpha, two


# ------------------------------------------- F-RT2-01 windows --

class PostValidationWindowTest(unittest.TestCase):
    """F-RT2-01: no claim settles over unverified bytes --
    swaps in BOTH post-validation windows refuse before
    the CURRENT write, in all three shapes."""

    def _assert_refused_unsettled(self, side, tmp, root):
        """The publish refused, CURRENT never moved, and
        the root fails closed (witness-ahead state) until
        human recovery."""
        self.assertEqual(
            (root / "CURRENT").read_text(encoding="utf-8"),
            "generation-000001\n")
        hw = json.loads(
            side.high_water_path(root).read_bytes())
        self.assertEqual(hw["generation_number"], 2)
        with self.assertRaises(side.SCE):
            side.restore(tmp / "tgt", root)

    def _created_at(self, side, window):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            reg, root, first, second = \
                _two_generations(side, tmp)

            def hook():
                base = _staging_dir(root) if window == "W" \
                    else root / "generation-000002"
                _swap_meta(base, side, created_at=MARKER_TS)

            kw = {"_witness_hook": hook} if window == "W" \
                else {"_publish_hook": hook}
            with self.assertRaises(side.SCE):
                reg.create_backup(root, **kw)
            self._assert_refused_unsettled(side, tmp, root)
            if window == "W":
                self._human_recovery(side, tmp, root,
                                       first, second)

    def _human_recovery(self, side, tmp, root, first,
                        second):
        """The documented procedure for a claimed
        generation that FAILED verification (module
        docstring, recovery (v)): never flip CURRENT to
        it; remove the unverified generation; roll the
        witness back by hand from the surviving CURRENT
        generation's verified values (its meta, and the
        components digest computed from its own files)."""
        gen2 = root / "generation-000002"
        hw = json.loads(
            side.high_water_path(root).read_bytes())
        # The claimed generation does NOT verify against
        # the witness -- its own bytes disprove the claim.
        self.assertNotEqual(side.digest_of(gen2),
                            hw["components_sha256"])
        shutil.rmtree(gen2)
        gen1 = root / "generation-000001"
        meta1 = json.loads((gen1 / side.META).read_bytes())
        payload = {
            "format": "issuance-backup-high-water/2",
            "kind": side.mod.ANCHOR_KIND,
            "registry_id": meta1["registry_id"],
            "generation_number": 1,
            "journal_seq": meta1["generation"],
            "journal_tip": meta1["journal_tip"],
            "components_sha256": side.digest_of(gen1)}
        hw_path = side.high_water_path(root)
        side.mod._write_file_atomic(
            hw_path.parent, hw_path.name,
            json.dumps(payload, ensure_ascii=False))
        # The root verifies clean again and generation 1
        # restores (first present, second absent).
        restored = side.restore(tmp / "tgt-after", root)
        self.assertTrue(side.has(restored, first))
        self.assertFalse(side.has(restored, second))

    def test_witness_window_created_at_ulid(self):
        self._created_at(SIDES[0], "W")

    def test_witness_window_created_at_revision(self):
        self._created_at(SIDES[1], "W")

    def test_publish_window_created_at_ulid(self):
        self._created_at(SIDES[0], "P")

    def test_publish_window_created_at_revision(self):
        self._created_at(SIDES[1], "P")

    def _full_set(self, side, window):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            reg_a, root, alt, alpha, two = _alt_set(side, tmp)

            def hook():
                base = _staging_dir(root) if window == "W" \
                    else root / "generation-000002"
                for comp, data in alt.items():
                    _rewrite(Path(base) / comp, data)

            kw = {"_witness_hook": hook} if window == "W" \
                else {"_publish_hook": hook}
            with self.assertRaises(side.SCE):
                reg_a.create_backup(root, **kw)
            self._assert_refused_unsettled(side, tmp, root)

    def test_witness_window_full_set_ulid(self):
        self._full_set(SIDES[0], "W")

    def test_witness_window_full_set_revision(self):
        self._full_set(SIDES[1], "W")

    def test_publish_window_full_set_ulid(self):
        self._full_set(SIDES[0], "P")

    def test_publish_window_full_set_revision(self):
        self._full_set(SIDES[1], "P")

    def _registry_id(self, side):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            reg, root, first, second = \
                _two_generations(side, tmp)
            gen1_meta = json.loads(
                (root / "generation-000001" /
                 side.META).read_bytes())
            rid = gen1_meta["registry_id"]
            fake = ("0" if rid[0] != "0" else "1") + rid[1:]

            def hook():
                _swap_meta(_staging_dir(root), side,
                           registry_id=fake)

            with self.assertRaises(side.SCE):
                reg.create_backup(root, _witness_hook=hook)
            self._assert_refused_unsettled(side, tmp, root)

    def test_witness_window_registry_id_ulid(self):
        self._registry_id(SIDES[0])

    def test_witness_window_registry_id_revision(self):
        self._registry_id(SIDES[1])


# --------------------------------------------- F-RT2-01 at rest --

class AtRestDigestTest(unittest.TestCase):
    """F-RT2-01 stronger form: the witness binds the
    published generation's bytes, so an at-rest
    divergence is detected on every load path -- the
    created_at-only edit no pre-F032 check could see,
    and a byte-level component edit that leaves every
    parsed value intact."""

    def _published_two(self, side, tmp):
        reg, root, first, second = \
            _two_generations(side, tmp)
        reg.create_backup(root)          # generation 2
        return reg, root, first, second

    def _created_at_at_rest(self, side):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            reg, root, first, second = \
                self._published_two(side, tmp)
            _swap_meta(root / "generation-000002", side,
                       created_at=MARKER_TS)
            with self.assertRaises(side.SCE):
                side.restore(tmp / "tgt", root)
            with self.assertRaises(side.SCE):
                reg.create_backup(root)

    def test_created_at_at_rest_ulid(self):
        self._created_at_at_rest(SIDES[0])

    def test_created_at_at_rest_revision(self):
        self._created_at_at_rest(SIDES[1])

    def _component_byte_at_rest(self, side):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            reg, root, first, second = \
                self._published_two(side, tmp)
            marker = root / "generation-000002" / side.MARKER
            # A trailing newline: every parsed value is
            # unchanged (the marker still validates), only
            # the BYTES diverge from the witnessed set.
            with open(marker, "ab") as f:
                f.write(b"\n")
            with self.assertRaises(side.SCE):
                side.restore(tmp / "tgt", root)

    def test_component_byte_at_rest_ulid(self):
        self._component_byte_at_rest(SIDES[0])

    def test_component_byte_at_rest_revision(self):
        self._component_byte_at_rest(SIDES[1])


# -------------------------------------------------- F-RT2-02 --

class MkdirEntrySeamsTest(unittest.TestCase):
    """F-RT2-02: no raw OSError escapes the backup
    create/restore entry paths (the gate's B3 shapes)."""

    def _create_root_parent_is_file(self, side):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            reg = side.make(tmp / "src" / "reg")
            side.issue(reg, "one")
            blocker = tmp / "blocker"
            blocker.write_bytes(b"x")
            root = blocker / "root"
            # Pre-fix: raw FileExistsError from
            # _mkdir_persisted. The taxonomy verdict is
            # StateRestoreError (an environment refusal of
            # the destination; nothing is written).
            with self.assertRaises(side.SRE):
                reg.create_backup(root)
            self.assertFalse(root.exists())

    def test_create_root_parent_is_file_ulid(self):
        self._create_root_parent_is_file(SIDES[0])

    def test_create_root_parent_is_file_revision(self):
        self._create_root_parent_is_file(SIDES[1])

    def _restore_target_parent_is_file(self, side):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            reg = side.make(tmp / "src" / "reg")
            side.issue(reg, "one")
            root = tmp / "root"
            reg.create_backup(root)
            blocker = tmp / "blocker"
            blocker.write_bytes(b"x")
            target = blocker / "tgt"
            # Pre-fix: raw NotADirectoryError from
            # _mkdir_persisted(directory).
            with self.assertRaises(side.SRE):
                side.restore(target, root)
            self.assertFalse(target.exists())

    def test_restore_target_parent_is_file_ulid(self):
        self._restore_target_parent_is_file(SIDES[0])

    def test_restore_target_parent_is_file_revision(self):
        self._restore_target_parent_is_file(SIDES[1])


if __name__ == "__main__":
    unittest.main()
