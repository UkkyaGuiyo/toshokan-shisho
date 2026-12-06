"""P2-BK-04: two different registries racing to publish
into one root; an external registry's publish attempt into
an owned root under crash injection; same-registry
concurrent publishes (plan section 2.6; F030-03).
"""
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from p2util import TESTS, child_json, run_bk_child  # noqa: E402

BK04 = TESTS / "bk04_child.py"


def _spawn(args):
    return subprocess.Popen(
        [sys.executable, str(BK04)] + [str(a) for a in args],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True)


def _finish(proc):
    out, err = proc.communicate(timeout=180)
    lines = [l for l in out.splitlines()
             if l.strip().startswith("{")]
    assert lines, "no JSON from child: %s / %s" % (out, err)
    return json.loads(lines[-1])


def _tree_hashes(root):
    out = {}
    for p in sorted(Path(root).rglob("*")):
        if p.is_file():
            out[str(p.relative_to(root))] = hashlib.sha256(
                p.read_bytes()).hexdigest()
    return out


class P2BK04RaceTest(unittest.TestCase):
    def test_two_registries_one_virgin_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            root = tmp / "backup"
            gate = tmp / "gate"
            pa = _spawn(["race", tmp / "srcA", root, gate])
            pb = _spawn(["race", tmp / "srcB", root, gate])
            gate.touch()
            out_a, out_b = _finish(pa), _finish(pb)
            results = sorted([out_a["result"],
                              out_b["result"]])
            # Exactly one binds the root; the other is
            # refused BEFORE writing bytes.
            self.assertEqual(results,
                             ["StateRestoreError", "ok"])
            winner = out_a if out_a["result"] == "ok" \
                else out_b
            gens = [p for p in root.iterdir()
                    if p.name.startswith("generation-")]
            self.assertEqual(len(gens), 1)
            meta = json.loads(
                (gens[0] / "backup_meta.json").read_text())
            self.assertEqual(meta["registry_id"],
                             winner["registry_id"])
            # No foreign staging residue in the root.
            self.assertEqual(
                [p.name for p in root.iterdir()
                 if p.name.startswith(".backup-stage")], [])
            # The winner's backup restores and contains its
            # issued ID.
            proc = run_bk_child("attempt_restore", "ulid",
                                tmp / "tgt", root)
            self.assertEqual(child_json(proc)["result"],
                             "ok")

    def test_external_publish_into_owned_root_crash(self):
        """Registry B attempts to publish into A's root,
        dying (os._exit) at the snapshot seam and at the
        binding check itself. A's root must remain
        byte-identical and restorable."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            root = tmp / "backup"
            proc = run_bk_child("setup", "ulid", tmp / "srcA",
                                root, 2, 1)
            self.assertEqual(child_json(proc)["result"],
                             "ok")
            before = _tree_hashes(root)
            witness = root.parent / (
                root.name + ".published-high-water.json")
            wit_before = witness.read_bytes()
            for boundary in ("snapshot", "binding"):
                with self.subTest(boundary=boundary):
                    proc = subprocess.run(
                        [sys.executable, str(BK04),
                         "external_crash", str(tmp / "srcB"),
                         str(root), boundary],
                        capture_output=True, text=True,
                        timeout=120)
                    self.assertEqual(proc.returncode, 97,
                                     proc.stderr[-600:])
                    self.assertEqual(_tree_hashes(root),
                                     before)
                    self.assertEqual(witness.read_bytes(),
                                     wit_before)
            proc = run_bk_child("attempt_restore", "ulid",
                                tmp / "tgt", root)
            self.assertEqual(child_json(proc)["result"],
                             "ok")

    def test_same_registry_concurrent_publishes(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            root = tmp / "backup"
            gate = tmp / "gate"
            src = tmp / "src"
            proc = run_bk_child("setup", "ulid", src, root,
                                1, 0)
            self.assertEqual(child_json(proc)["result"],
                             "ok")
            pa = _spawn(["same_registry", src, root, gate])
            pb = _spawn(["same_registry", src, root, gate])
            gate.touch()
            out_a, out_b = _finish(pa), _finish(pb)
            self.assertEqual(out_a["result"], "ok", out_a)
            self.assertEqual(out_b["result"], "ok", out_b)
            gens = sorted(p.name for p in root.iterdir()
                          if p.name.startswith("generation-"))
            self.assertEqual(gens, ["generation-000001",
                                    "generation-000002"])
            proc = run_bk_child("attempt_restore", "ulid",
                                tmp / "tgt", root)
            self.assertEqual(child_json(proc)["result"],
                             "ok")


if __name__ == "__main__":
    unittest.main()
