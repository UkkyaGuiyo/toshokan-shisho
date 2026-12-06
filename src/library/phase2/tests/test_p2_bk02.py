"""P2-BK-02: verified-bytes == restored-bytes, at
operational scale (plan section 2.6; F030-01 / F022-03).

A child process restores a backup of a registry with a
~2000-entry journal (real file sizes, not toys) while the
leaf safe-read function counts reads per input name:
CURRENT, the high-water witness and the four generation
components must each be read EXACTLY ONCE. A swap injection
(alternate history, same registry_id, same journal seq,
different tip, swapped in mid-load) must make restore Fail
Closed with NOTHING written to the destination. In the
normal case the restored files must be byte-identical to
the verified generation bytes.
"""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from p2util import PHASE1  # noqa: E402

CHILD = """
import json, shutil, sys
sys.path.insert(0, {p1!r})
import ulid_issuance as mod
from pathlib import Path

tmp = Path(sys.argv[1])
mode = sys.argv[2]
src, root = tmp / "src", tmp / "backup"
reg = mod.ULIDRegistry(src)
issuer = mod.MonotonicULIDIssuer(reg)
for _ in range(2000):
    issuer.issue()
reg.create_backup(root)
gen = root / "generation-000001"
original = {{name: (gen / name).read_bytes() for name in
            ("ulid_registry.journal.jsonl",
             "ulid_registry.json",
             "ulid_registry.initialized",
             "backup_meta.json")}}

counts = {{}}
real_at = mod._safe_read_bytes_at
def counting(fd, name, *a, **k):
    counts[name] = counts.get(name, 0) + 1
    return real_at(fd, name, *a, **k)

if mode == "swap":
    # Build the alternate history (F030 technique): copy
    # the state, diverge at the same seq with a different
    # tip, take ITS components.
    alt_dir = tmp / "alt"
    shutil.copytree(src, alt_dir)
    shutil.copy2(tmp / "src.ulid-anchor.json",
                 tmp / "alt.ulid-anchor.json")
    alt = mod.ULIDRegistry(alt_dir)
    mod.MonotonicULIDIssuer(alt).issue()
    alt_root = tmp / "alt-backup"
    alt.create_backup(alt_root)
    alt_gen = alt_root / "generation-000001"
    alt_components = {{name: (alt_gen / name).read_bytes()
                       for name in original}}
    seen = {{"n": 0}}
    def swapping(fd, name, *a, **k):
        if name in alt_components:
            seen["n"] += 1
            if seen["n"] == 2:
                # Mid-load: replace the whole generation
                # with the alternate history's files.
                for n2, data in alt_components.items():
                    (gen / n2).write_bytes(data)
        return counting(fd, name, *a, **k)
    mod._safe_read_bytes_at = swapping
else:
    mod._safe_read_bytes_at = counting

try:
    restored = mod.ULIDRegistry.restore(tmp / "tgt", root)
    result = "ok"
except Exception as exc:
    result = type(exc).__name__
tgt = tmp / "tgt"
written = {{}}
if tgt.exists():
    for name in original:
        p = tgt / name
        if p.exists():
            written[name] = p.read_bytes() == original[name]
print(json.dumps({{"result": result, "counts": counts,
                  "written_matches": written}}))
"""


def _run(mode, tmp):
    code = CHILD.format(p1=str(PHASE1))
    driver = ("import sys\nsys.argv = ['bk02', %r, %r]\n%s"
              % (tmp, mode, code))
    proc = subprocess.run([sys.executable, "-c", driver],
                          capture_output=True, text=True,
                          timeout=300)
    assert proc.returncode == 0, proc.stderr[-1200:]
    return json.loads(proc.stdout.strip())


class P2BK02Test(unittest.TestCase):
    def test_single_read_and_byte_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = _run("normal", tmp)
            self.assertEqual(out["result"], "ok", out)
            counts = out["counts"]
            for name in ("CURRENT",
                         "backup.published-high-water.json",
                         "ulid_registry.journal.jsonl",
                         "ulid_registry.json",
                         "ulid_registry.initialized",
                         "backup_meta.json"):
                self.assertEqual(counts.get(name), 1,
                                 (name, counts))
            # Restored bytes are exactly the verified bytes.
            # The restore target receives the three registry
            # state components; backup_meta.json remains
            # generation metadata and is not copied into the
            # restored registry directory.
            self.assertTrue(
                all(out["written_matches"].values()),
                out["written_matches"])
            self.assertEqual(len(out["written_matches"]), 3)
            self.assertEqual(
                set(out["written_matches"]),
                {"ulid_registry.journal.jsonl",
                 "ulid_registry.json",
                 "ulid_registry.initialized"})

    def test_mid_load_swap_fails_closed_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = _run("swap", tmp)
            self.assertEqual(out["result"],
                             "StateCorruptedError", out)
            self.assertEqual(out["written_matches"], {})


if __name__ == "__main__":
    unittest.main()
