"""F030 regression tests for the design-review
full-surface audit.

Her findings, encoded adversarially:

  * F030-01 (CRITICAL): restore() read the backup TWICE
    -- once inside _verify_current_witness() to verify,
    once again to restore -- and the second read was
    checked only for internal consistency, never against
    the witness. Swapping the generation's four files for
    an alternate history (same registry_id, same journal
    seq, different tip) between the reads restored the
    alternate history while the witness pointed at the
    original. The fix is structural: _load_published_set()
    reads CURRENT, the witness and the four components
    EXACTLY ONCE and verifies those same bytes against
    the witness; restore writes only those bytes.

  * F030-02 (HIGH): backup inputs had no file-type
    discipline: Path.read_bytes() after exists(), so a
    FIFO could block forever, a symlink was followed,
    and a broken symlink masqueraded as absence. The
    safe-read path refuses all of these before/at open.

  * F030-03 (HIGH): the F029 binding check ran only
    after the publisher's staging -- containing its
    journal/snapshot/marker/meta -- had been written
    INSIDE the owner's root. A crash in that window left
    foreign component bytes in the owner's root. The
    order is now: source snapshot (lock released),
    destination lock, binding + consistency on the
    single load, THEN staging creation, all under the
    same destination lock.

  * F030-04 (MEDIUM): backup meta type validation --
    generation=True and created_at={...} were accepted
    (True == 1). Strict typed validation now.

  * F030-05 (recommended): probe and publication rename
    re-opened the root path separately; swapping the
    root directory between the opens wedged publication
    into a wrong/empty directory. One held root FD now
    serves probe, staging, reads, scans and the rename.

Crash tests use real subprocesses killed with os._exit
at the named point (an in-process exception cannot
model a crash: the finally cleanup would run).
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import revision_issuance
import ulid_issuance
from revision_issuance import (StateCorruptedError as RevCorrupted,
                              StateLostError as RevLost,
                              StateRestoreError as RevRestoreError,
                              StoredRevisionIssuer)
from ulid_issuance import (MonotonicULIDIssuer, StateCorruptedError,
                           StateLostError, StateRestoreError,
                           ULIDRegistry)

PHASE1 = Path(__file__).resolve().parent.parent


def _read_json(path):
    with Path(path).open(encoding="utf-8") as f:
        return json.load(f)


def _high_water_of(backup_root):
    backup_root = Path(backup_root)
    return backup_root.parent / (
        backup_root.name + ".published-high-water.json")


def _published_gen(backup_root):
    backup_root = Path(backup_root)
    name = (backup_root / "CURRENT").read_text(
        encoding="utf-8").strip()
    return backup_root / name


def _tree_bytes(root):
    """{relative name: bytes} for every file under root."""
    root = Path(root)
    out = {}
    if not root.is_dir():
        return out
    for path in sorted(root.rglob("*")):
        if path.is_file() and not path.is_symlink():
            out[str(path.relative_to(root))] = path.read_bytes()
    return out


def _run_driver(code, *args):
    """Run a driver snippet in a subprocess with phase1 on
    sys.path; returns the CompletedProcess."""
    driver = "import os, sys\nsys.path.insert(0, %r)\n%s" % (
        str(PHASE1), code)
    return subprocess.run(
        [sys.executable, "-c", driver, *[str(a) for a in args]],
        capture_output=True, text=True, timeout=120)


# ------------------------------------------------------------- F030-01 --

class SingleReadRestoreMixin:
    """Her F030-01 repro, step for step, per issuer:
    two registries sharing one registry_id (a copied state
    directory), divergent histories at the SAME journal
    seq with DIFFERENT tips; the alternate history's
    components are swapped into the published generation.
    The single load must refuse (tip != witness) and the
    destination must receive NOTHING."""

    def test_alternate_history_swap_refused_destination_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            reg_a, root, alt_components = \
                self._make_alternate_history(tmp)
            gen = _published_gen(root)
            # Swap the published generation's four files for
            # the alternate history's, in place.
            for name, data in alt_components.items():
                (gen / name).write_bytes(data)
            tgt = tmp / "tgt"
            with self.assertRaises(self.corrupted):
                self.issuer_cls.restore(tgt, root)
            # The destination received nothing at all.
            for name in self.state_file_names:
                self.assertFalse((tgt / name).exists())

    def test_swap_after_the_single_read_cannot_change_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            reg_a, root, alt_components = \
                self._make_alternate_history(tmp)
            gen = _published_gen(root)
            original = {name: (gen / name).read_bytes()
                        for name in alt_components}

            def swap():
                for name, data in alt_components.items():
                    (gen / name).write_bytes(data)

            # Her repro swaps the files immediately after
            # the VERIFICATION read, before the restore
            # read. On the pre-fix code that seam is
            # _read_backup_components (the second read);
            # on the fixed code there is no second read, so
            # the swap is applied at _pre_lock_hook, which
            # fires after the single load. Either way the
            # restored bytes must be the VERIFIED ones.
            if hasattr(self.issuer_cls,
                       "_load_published_set"):
                # Fixed code: _read_backup_components is
                # part of the single load itself; the seam
                # after the load is _pre_lock_hook.
                restored = self.issuer_cls.restore(
                    tmp / "tgt", root, _pre_lock_hook=swap)
            else:
                # Pre-fix code: verification completes inside
                # _resolve_backup_set (which itself reads the
                # components and checks them against the
                # witness); restore then reads them AGAIN.
                # The seam between the two reads is the
                # return of _resolve_backup_set.
                orig = self.issuer_cls._resolve_backup_set

                def swapped(instance, backup_dir):
                    gen_dir = orig(instance, backup_dir)
                    swap()
                    return gen_dir

                with mock.patch.object(
                        self.issuer_cls,
                        "_resolve_backup_set", swapped):
                    restored = self.issuer_cls.restore(
                        tmp / "tgt", root)
            tgt = tmp / "tgt"
            self.assertEqual(
                (tgt / self.journal_name).read_bytes(),
                original[self.journal_name])
            self.assert_restored_is_a(restored)

    def test_each_backup_input_read_exactly_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            src = tmp / "src"
            root = tmp / "backup"
            registry = self.make_registry(src)
            self.issue_one(registry)
            registry.create_backup(root)
            module = self.module
            self.assertTrue(
                hasattr(module, "_safe_read_bytes_at"),
                "the single safe-read path must exist")
            counts = {}
            counts_path = {}
            real_at = module._safe_read_bytes_at
            real_path = module._safe_read_bytes

            def counting_at(dir_fd, name, source, max_bytes=None):
                counts[name] = counts.get(name, 0) + 1
                return real_at(dir_fd, name, source,
                               max_bytes)

            def counting_path(path, source, max_bytes=None):
                counts_path[Path(path).name] = \
                    counts_path.get(Path(path).name, 0) + 1
                return real_path(path, source, max_bytes)

            with mock.patch.object(module, "_safe_read_bytes_at",
                                   counting_at), \
                    mock.patch.object(module, "_safe_read_bytes",
                                      counting_path):
                self.issuer_cls.restore(tmp / "tgt", root)
            self.assertEqual(counts.get("CURRENT"), 1)
            for name in self.component_names:
                self.assertEqual(
                    counts.get(name), 1,
                    "%s read %s times" % (name, counts.get(name)))
            # The witness is read once through the path form,
            # which delegates exactly once to the fd form:
            # one logical read, one delegation.
            witness_name = (root.name
                            + ".published-high-water.json")
            self.assertEqual(counts_path.get(witness_name), 1)
            self.assertEqual(counts.get(witness_name), 1)


class SingleReadRestoreULIDTest(SingleReadRestoreMixin,
                                unittest.TestCase):
    module = ulid_issuance
    issuer_cls = ULIDRegistry
    corrupted = StateCorruptedError
    journal_name = "ulid_registry.journal.jsonl"
    state_file_names = ("ulid_registry.json",
                        "ulid_registry.journal.jsonl",
                        "ulid_registry.initialized")
    component_names = ("ulid_registry.journal.jsonl",
                       "ulid_registry.json",
                       "ulid_registry.initialized",
                       "backup_meta.json")

    def make_registry(self, directory):
        return ULIDRegistry(directory)

    def issue_one(self, registry):
        return MonotonicULIDIssuer(registry).issue()

    def _make_alternate_history(self, tmp):
        import shutil
        src = tmp / "src"
        registry = ULIDRegistry(src)
        issuer = MonotonicULIDIssuer(registry)
        issuer.issue()                       # seq 1 (shared)
        # Copy the live state: same registry_id, same journal.
        alt_dir = tmp / "alt"
        shutil.copytree(src, alt_dir)
        shutil.copy2(
            tmp / "src.ulid-anchor.json",
            tmp / "alt.ulid-anchor.json")
        alt = ULIDRegistry(alt_dir)
        # Diverge at the same seq: A issues one ID, the
        # alternate issues a different one. Both reach seq 2
        # with different tips.
        kept = issuer.issue()
        other = MonotonicULIDIssuer(alt).issue()
        self.assertNotEqual(kept, other)
        root = tmp / "backup"
        registry.create_backup(root)         # witness: A's tip
        alt_root = tmp / "alt-backup"
        alt.create_backup(alt_root)
        alt_gen = _published_gen(alt_root)
        alt_components = {
            name: (alt_gen / name).read_bytes()
            for name in self.component_names}
        self._kept = kept
        return registry, root, alt_components

    def assert_restored_is_a(self, restored):
        self.assertTrue(restored.contains(self._kept))


class SingleReadRestoreRevisionTest(SingleReadRestoreMixin,
                                    unittest.TestCase):
    module = revision_issuance
    issuer_cls = StoredRevisionIssuer
    corrupted = RevCorrupted
    journal_name = "revision_state.journal.jsonl"
    state_file_names = ("revision_state.json",
                        "revision_state.journal.jsonl",
                        "revision_state.initialized")
    component_names = ("revision_state.journal.jsonl",
                       "revision_state.json",
                       "revision_state.initialized",
                       "backup_meta.json")

    def make_registry(self, directory):
        return StoredRevisionIssuer(directory)

    def issue_one(self, registry):
        return registry.issue("rec")

    def _make_alternate_history(self, tmp):
        import shutil
        src = tmp / "src"
        issuer = StoredRevisionIssuer(src)
        issuer.issue("shared")               # seq 1 (shared)
        alt_dir = tmp / "alt"
        shutil.copytree(src, alt_dir)
        shutil.copy2(
            tmp / "src.revision-anchor.json",
            tmp / "alt.revision-anchor.json")
        alt = StoredRevisionIssuer(alt_dir)
        # Diverge at the same seq with different content:
        # A issues a revision for "branch_A", the alternate
        # for "branch_B". Both journals reach seq 2, tips
        # differ.
        issuer.issue("branch_A")
        alt.issue("branch_B")
        root = tmp / "backup"
        issuer.create_backup(root)           # witness: A's tip
        alt_root = tmp / "alt-backup"
        alt.create_backup(alt_root)
        alt_gen = _published_gen(alt_root)
        alt_components = {
            name: (alt_gen / name).read_bytes()
            for name in self.component_names}
        return issuer, root, alt_components

    def assert_restored_is_a(self, restored):
        self.assertEqual(restored.last_issued("branch_A"), 1)
        self.assertEqual(restored.last_issued("branch_B"), 0)


# ------------------------------------------------------------- F030-02 --

class SafeReadPathMixin:
    """Her F030-02 table, per issuer. FIFO cases run the
    restore on a thread with a join timeout: the pre-fix
    code blocks on the FIFO forever, so 'refused
    immediately' is only meaningful with a clock."""

    def _published(self, tmp):
        src = tmp / "src"
        root = tmp / "backup"
        registry = self.make_registry(src)
        self.issue_one(registry)
        registry.create_backup(root)
        return registry, root

    def _restore_with_timeout(self, tgt, root):
        outcome = {}

        def run():
            try:
                self.issuer_cls.restore(tgt, root)
                outcome["result"] = "restored"
            except BaseException as exc:  # noqa: BLE001
                outcome["error"] = exc

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        thread.join(15)
        self.assertFalse(
            thread.is_alive(),
            "restore blocked (FIFO read?) instead of "
            "refusing immediately")
        return outcome

    def test_normal_file_control(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            _, root = self._published(tmp)
            outcome = self._restore_with_timeout(tmp / "tgt",
                                                 root)
            self.assertEqual(outcome.get("result"), "restored")

    def test_fifo_current_refused_immediately(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            _, root = self._published(tmp)
            (root / "CURRENT").unlink()
            os.mkfifo(root / "CURRENT")
            outcome = self._restore_with_timeout(tmp / "tgt",
                                                 root)
            self.assertIsInstance(outcome.get("error"),
                                  self.corrupted)

    def test_fifo_component_refused_immediately(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            _, root = self._published(tmp)
            gen = _published_gen(root)
            (gen / self.journal_name).unlink()
            os.mkfifo(gen / self.journal_name)
            outcome = self._restore_with_timeout(tmp / "tgt",
                                                 root)
            self.assertIsInstance(outcome.get("error"),
                                  self.corrupted)

    def test_symlink_component_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            _, root = self._published(tmp)
            gen = _published_gen(root)
            real = tmp / "elsewhere"
            real.write_bytes((gen / self.journal_name)
                             .read_bytes())
            (gen / self.journal_name).unlink()
            os.symlink(real, gen / self.journal_name)
            with self.assertRaises(self.corrupted):
                self.issuer_cls.restore(tmp / "tgt", root)

    def test_symlink_current_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            _, root = self._published(tmp)
            real = tmp / "current-elsewhere"
            real.write_text("generation-000001\n",
                            encoding="utf-8")
            (root / "CURRENT").unlink()
            os.symlink(real, root / "CURRENT")
            with self.assertRaises(self.corrupted):
                self.issuer_cls.restore(tmp / "tgt", root)

    def test_broken_symlink_current_is_anomaly_not_absence(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            _, root = self._published(tmp)
            (root / "CURRENT").unlink()
            os.symlink(tmp / "does-not-exist", root / "CURRENT")
            # NOT StateLostError (absence semantics): a broken
            # link is present-but-anomalous -> corruption.
            with self.assertRaises(self.corrupted):
                self.issuer_cls.restore(tmp / "tgt", root)

    def test_broken_symlink_witness_is_anomaly_not_absence(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            _, root = self._published(tmp)
            witness = _high_water_of(root)
            witness.unlink()
            os.symlink(tmp / "does-not-exist", witness)
            with self.assertRaises(self.corrupted):
                self.issuer_cls.restore(tmp / "tgt", root)

    def test_directory_in_component_place_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            _, root = self._published(tmp)
            gen = _published_gen(root)
            (gen / "backup_meta.json").unlink()
            (gen / "backup_meta.json").mkdir()
            with self.assertRaises(self.corrupted):
                self.issuer_cls.restore(tmp / "tgt", root)

    def test_generation_directory_as_symlink_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            _, root = self._published(tmp)
            gen = _published_gen(root)
            moved = tmp / "gen-real"
            gen.rename(moved)
            os.symlink(moved, gen)
            with self.assertRaises(self.corrupted):
                self.issuer_cls.restore(tmp / "tgt", root)

    def test_oversize_component_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            _, root = self._published(tmp)
            with mock.patch.object(self.module,
                                   "BACKUP_MAX_FILE_BYTES", 16):
                with self.assertRaises(self.corrupted):
                    self.issuer_cls.restore(tmp / "tgt", root)


class SafeReadPathULIDTest(SafeReadPathMixin, unittest.TestCase):
    module = ulid_issuance
    issuer_cls = ULIDRegistry
    corrupted = StateCorruptedError
    journal_name = "ulid_registry.journal.jsonl"

    def make_registry(self, directory):
        return ULIDRegistry(directory)

    def issue_one(self, registry):
        return MonotonicULIDIssuer(registry).issue()


class SafeReadPathRevisionTest(SafeReadPathMixin,
                               unittest.TestCase):
    module = revision_issuance
    issuer_cls = StoredRevisionIssuer
    corrupted = RevCorrupted
    journal_name = "revision_state.journal.jsonl"

    def make_registry(self, directory):
        return StoredRevisionIssuer(directory)

    def issue_one(self, registry):
        return registry.issue("rec")


# ------------------------------------------------------------- F030-03 --

class BindingBeforeStagingMixin:
    """Her F030-03 repro and race, per issuer: a foreign
    registry's publish attempt -- clean, or killed
    mid-attempt in a subprocess -- leaves the owner's
    root byte-for-byte untouched, with no foreign body
    bytes anywhere in it."""

    def test_foreign_publish_refused_root_byte_identical(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            owner, root = self._owner_with_backup(tmp)
            before = _tree_bytes(root)
            witness_before = _high_water_of(root).read_bytes()
            foreign = self.make_registry(tmp / "foreign")
            self.issue_one(foreign)
            with self.assertRaises(self.restore_error):
                foreign.create_backup(root)
            self.assertEqual(_tree_bytes(root), before)
            self.assertEqual(_high_water_of(root).read_bytes(),
                             witness_before)
            self.assertEqual(
                [n for n in before if "backup-stage" in n], [])

    def test_foreign_publish_killed_mid_attempt_root_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            owner, root = self._owner_with_backup(tmp)
            before = _tree_bytes(root)
            witness_before = _high_water_of(root).read_bytes()
            foreign_dir = tmp / "foreign"
            foreign = self.make_registry(foreign_dir)
            self.issue_one(foreign)
            # Kill the foreign publisher DURING its
            # verification load of the owner's root -- the
            # first thing its publish does there. Even so,
            # no foreign byte may exist in the root.
            code = (
                "from %s import %s\n"
                "%s._load_published_set = "
                "lambda self, b, fd: os._exit(3)\n"
                "reg = %s(%r)\n"
                "reg.create_backup(%r)\n"
                % (self.module_name, self.cls_name,
                   self.cls_name, self.cls_name,
                   str(foreign_dir), str(root)))
            proc = _run_driver(code)
            self.assertEqual(proc.returncode, 3,
                             proc.stderr[-500:])
            self.assertEqual(_tree_bytes(root), before)
            self.assertEqual(_high_water_of(root).read_bytes(),
                             witness_before)

    def test_simultaneous_first_publication_race(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            root = tmp / "backup"
            reg_a = self.make_registry(tmp / "a")
            reg_b = self.make_registry(tmp / "b")
            values = {"a": self.issue_one(reg_a),
                      "b": self.issue_one(reg_b)}
            barrier = threading.Barrier(2)
            outcomes = {}

            def run(key, reg):
                try:
                    barrier.wait(30)
                    reg.create_backup(root)
                    outcomes[key] = "published"
                except BaseException as exc:  # noqa: BLE001
                    outcomes[key] = exc

            threads = [threading.Thread(target=run,
                                        args=("a", reg_a)),
                       threading.Thread(target=run,
                                        args=("b", reg_b))]
            for t in threads:
                t.start()
            for t in threads:
                t.join(30)
            published = [k for k, v in outcomes.items()
                         if v == "published"]
            refused = [v for v in outcomes.values()
                       if isinstance(v, self.restore_error)]
            self.assertEqual(len(published), 1, outcomes)
            self.assertEqual(len(refused), 1, outcomes)
            # The root restores the WINNER's state, and every
            # meta in the root names the winner's registry.
            winner = reg_a if published == ["a"] else reg_b
            restored = self.issuer_cls.restore(tmp / "tgt",
                                               root)
            self.assert_restored_winner(restored,
                                        values[published[0]])
            gen = _published_gen(root)
            meta = _read_json(gen / "backup_meta.json")
            self.assertEqual(meta["registry_id"],
                             self.registry_id_of(winner))

    def test_owner_crash_after_stage_creation_leaves_own_residue(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            owner, root = self._owner_with_backup(tmp)
            self.issue_one(owner)
            owner_id = self.registry_id_of(owner)
            # Kill the OWNER's second publish just after its
            # staging directory is created inside its own
            # root: the residue is the owner's own, is
            # reported as residue, and generation 1 still
            # restores.
            code = (
                "from %s import %s\n"
                "real_mkdir = os.mkdir\n"
                "def killer(path, *a, **k):\n"
                "    r = real_mkdir(path, *a, **k)\n"
                "    if isinstance(path, str) and \\\n"
                "            path.startswith('.backup-stage-'):\n"
                "        os._exit(4)\n"
                "    return r\n"
                "os.mkdir = killer\n"
                "reg = %s(%r)\n"
                "reg.create_backup(%r)\n"
                % (self.module_name, self.cls_name,
                   self.cls_name, str(tmp / "src"), str(root)))
            proc = _run_driver(code)
            self.assertEqual(proc.returncode, 4,
                             proc.stderr[-500:])
            stages = [p for p in root.iterdir()
                      if p.name.startswith(".backup-stage-")]
            self.assertEqual(len(stages), 1)
            # The residue is the OWNER's own staging (its
            # meta names the owner's registry) -- never a
            # foreign registry's bytes.
            restored = self.issuer_cls.restore(tmp / "tgt",
                                               root)
            self.assertEqual(restored.backup_residue,
                             [stages[0].name])
            self.assert_restored_matches(restored, owner,
                                         first_only=True)
            self.assertEqual(
                _read_json(_published_gen(root)
                           / "backup_meta.json")["registry_id"],
                owner_id)


class BindingBeforeStagingULIDTest(BindingBeforeStagingMixin,
                                   unittest.TestCase):
    module = ulid_issuance
    module_name = "ulid_issuance"
    cls_name = "ULIDRegistry"
    issuer_cls = ULIDRegistry
    restore_error = StateRestoreError
    corrupted = StateCorruptedError

    def make_registry(self, directory):
        return ULIDRegistry(directory)

    def issue_one(self, registry):
        value = MonotonicULIDIssuer(registry).issue()
        self._issued = getattr(self, "_issued", {})
        self._issued[id(registry)] = value
        return value

    def _owner_with_backup(self, tmp):
        owner = ULIDRegistry(tmp / "src")
        self._first = MonotonicULIDIssuer(owner).issue()
        owner.create_backup(tmp / "backup")
        return owner, tmp / "backup"

    def registry_id_of(self, registry):
        anchor = Path(str(registry.dir) + ".ulid-anchor.json")
        return _read_json(anchor)["registry_id"]

    def assert_restored_matches(self, restored, winner,
                                first_only=False):
        self.assertTrue(restored.contains(self._first))

    def assert_restored_winner(self, restored, value):
        self.assertTrue(restored.contains(value))


class BindingBeforeStagingRevisionTest(BindingBeforeStagingMixin,
                                       unittest.TestCase):
    module = revision_issuance
    module_name = "revision_issuance"
    cls_name = "StoredRevisionIssuer"
    issuer_cls = StoredRevisionIssuer
    restore_error = RevRestoreError
    corrupted = RevCorrupted

    def make_registry(self, directory):
        return StoredRevisionIssuer(directory)

    def issue_one(self, registry):
        return registry.issue("rec")

    def _owner_with_backup(self, tmp):
        owner = StoredRevisionIssuer(tmp / "src")
        owner.issue("rec")
        owner.create_backup(tmp / "backup")
        return owner, tmp / "backup"

    def registry_id_of(self, registry):
        anchor = Path(str(registry.dir)
                      + ".revision-anchor.json")
        return _read_json(anchor)["registry_id"]

    def assert_restored_matches(self, restored, winner,
                                first_only=False):
        self.assertEqual(restored.last_issued("rec"), 1)

    def assert_restored_winner(self, restored, value):
        self.assertEqual(restored.last_issued("rec"), 1)


# ------------------------------------------------------------- F030-04 --

class StrictMetaMixin:
    """Her F030-04 repro values, per issuer: the published
    generation's meta is rewritten with one ill-typed
    field at a time; restore must refuse every one."""

    def _with_mutated_meta(self, tmp, mutate):
        src = tmp / "src"
        root = tmp / "backup"
        registry = self.make_registry(src)
        self.issue_one(registry)
        registry.create_backup(root)
        gen = _published_gen(root)
        meta = _read_json(gen / "backup_meta.json")
        mutate(meta)
        (gen / "backup_meta.json").write_text(
            json.dumps(meta), encoding="utf-8")
        return root

    def test_meta_type_table(self):
        cases = {
            "generation_true": lambda m: m.update(
                generation=True),
            "generation_float": lambda m: m.update(
                generation=1.0),
            "created_at_dict": lambda m: m.update(
                created_at={"not": "a timestamp"}),
            "created_at_no_timezone": lambda m: m.update(
                created_at="2030-01-04T00:00:00"),
            "created_at_garbage": lambda m: m.update(
                created_at="not a timestamp"),
            "journal_tip_short": lambda m: m.update(
                journal_tip="abcd"),
            "registry_id_empty": lambda m: m.update(
                registry_id=""),
            "format_wrong": lambda m: m.update(
                format="issuance-backup/2"),
        }
        for label, mutate in cases.items():
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as tmp:
                    root = self._with_mutated_meta(
                        Path(tmp), mutate)
                    with self.assertRaises(self.corrupted):
                        self.issuer_cls.restore(
                            Path(tmp) / "tgt", root)


class StrictMetaULIDTest(StrictMetaMixin, unittest.TestCase):
    issuer_cls = ULIDRegistry
    corrupted = StateCorruptedError

    def make_registry(self, directory):
        return ULIDRegistry(directory)

    def issue_one(self, registry):
        return MonotonicULIDIssuer(registry).issue()


class StrictMetaRevisionTest(StrictMetaMixin,
                             unittest.TestCase):
    issuer_cls = StoredRevisionIssuer
    corrupted = RevCorrupted

    def make_registry(self, directory):
        return StoredRevisionIssuer(directory)

    def issue_one(self, registry):
        return registry.issue("rec")


# ------------------------------------------------------------- F030-05 --

class HeldRootFdMixin:
    """Her F030-05 repro, per issuer: during publication
    (at the _witness_hook seam, after the witness update,
    before the rename) the backup root directory is moved
    aside and an empty directory is created at its path.
    Pre-fix, the rename re-opened the path and wedged
    into the empty directory (FileNotFoundError, witness
    claiming a generation the old root never received).
    With one held FD, the rename lands in the ORIGINAL
    directory; publication does not wedge into the wrong
    directory, and the resulting split state is detected
    Fail Closed by the next load, never silently served.
    """

    def test_root_swap_mid_publish_rename_uses_held_fd(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            src = tmp / "src"
            root = tmp / "backup"
            registry = self.make_registry(src)
            self.issue_one(registry)
            registry.create_backup(root)     # generation 1
            self.issue_one(registry)
            moved = tmp / "backup-moved"

            def swap_root():
                root.rename(moved)
                root.mkdir()

            # Publication completes against the held FD:
            # no FileNotFoundError wedge.
            registry.create_backup(root, _witness_hook=swap_root)
            # The rename hit the ORIGINAL (moved-aside)
            # directory, not the empty replacement.
            self.assertTrue(
                (moved / "generation-000002").is_dir())
            meta = _read_json(moved / "generation-000002"
                              / "backup_meta.json")
            self.assertEqual(meta["registry_id"],
                             self.registry_id_of(registry))
            # The replacement directory at the root path
            # holds only the path-written CURRENT for
            # generation 2 and no generations: the next
            # load detects the inconsistency and fails
            # closed instead of serving wrong data.
            with self.assertRaises(
                    (self.corrupted, self.lost)):
                self.issuer_cls.restore(tmp / "tgt", root)
            # The moved-aside original is likewise unusable
            # without human reconciliation: its CURRENT
            # names 1 while the (name-paired) witness
            # association is broken by the rename itself --
            # Fail Closed (lost or corrupted), never a
            # silent rollback to generation 1.
            with self.assertRaises((self.corrupted, self.lost)):
                self.issuer_cls.restore(tmp / "tgt2", moved)


class HeldRootFdULIDTest(HeldRootFdMixin, unittest.TestCase):
    issuer_cls = ULIDRegistry
    corrupted = StateCorruptedError
    lost = StateLostError

    def make_registry(self, directory):
        return ULIDRegistry(directory)

    def issue_one(self, registry):
        return MonotonicULIDIssuer(registry).issue()

    def registry_id_of(self, registry):
        anchor = Path(str(registry.dir) + ".ulid-anchor.json")
        return _read_json(anchor)["registry_id"]


class HeldRootFdRevisionTest(HeldRootFdMixin,
                             unittest.TestCase):
    issuer_cls = StoredRevisionIssuer
    corrupted = RevCorrupted
    lost = RevLost

    def make_registry(self, directory):
        return StoredRevisionIssuer(directory)

    def issue_one(self, registry):
        return registry.issue("rec")

    def registry_id_of(self, registry):
        anchor = Path(str(registry.dir)
                      + ".revision-anchor.json")
        return _read_json(anchor)["registry_id"]


if __name__ == "__main__":
    unittest.main()
