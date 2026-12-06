"""Child driver for P2-BK-03: build a real backup, mutate
one input slot into a non-regular / link / broken / directory
/ oversize form, then attempt restore or create_backup and
report the exception class + elapsed seconds as JSON.

Usage: bk03_child.py <slot> <form> <op> <workdir>
slots : CURRENT witness journal snapshot marker meta gendir
forms : fifo symlink brokenlink directory file oversize
ops   : restore publish
"""
import json
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parent.parent.parent / "phase1"))
import ulid_issuance as mod  # noqa: E402

STATE_FILES = {"journal": "ulid_registry.journal.jsonl",
               "snapshot": "ulid_registry.json",
               "marker": "ulid_registry.initialized",
               "meta": "backup_meta.json"}


def _slot_path(slot, root):
    if slot == "CURRENT":
        return root / "CURRENT"
    if slot == "witness":
        return root.parent / (root.name +
                              ".published-high-water.json")
    gen = root / "generation-000001"
    if slot == "gendir":
        return gen
    return gen / STATE_FILES[slot]


def _mutate(path, form, root):
    if form == "oversize":
        with open(path, "wb") as f:
            f.truncate(300 * 1024 * 1024)  # > 256MiB cap
        return
    saved = None
    if path.is_dir() and not path.is_symlink():
        import shutil
        saved = path.parent / (path.name + ".saved")
        shutil.copytree(path, saved)
        shutil.rmtree(path)
    else:
        saved = path.parent / (path.name + ".saved")
        path.rename(saved)
    if form == "fifo":
        os.mkfifo(path)
    elif form == "symlink":
        # A symlink to ANOTHER VALID file: must be refused,
        # never followed.
        target = saved if saved.is_file() else \
            next(p for p in root.iterdir() if p.is_file())
        path.symlink_to(target)
    elif form == "brokenlink":
        path.symlink_to(path.parent / "does-not-exist")
    elif form == "directory":
        path.mkdir()
    elif form == "file":
        path.write_bytes(b"not a directory")
    else:
        raise ValueError(form)


def main(argv):
    slot, form, op = argv[1], argv[2], argv[3]
    work = Path(argv[4])
    src, root = work / "src", work / "backup"
    reg = mod.ULIDRegistry(src)
    issuer = mod.MonotonicULIDIssuer(reg)
    issuer.issue()
    reg.create_backup(root)
    target = _slot_path(slot, root)
    _mutate(target, form, root)
    t0 = time.monotonic()
    try:
        if op == "restore":
            mod.ULIDRegistry.restore(work / "tgt", root)
        else:
            reg2 = mod.ULIDRegistry(src)
            reg2.create_backup(root)
        result = "ok"
    except Exception as exc:
        result = type(exc).__name__
    elapsed = time.monotonic() - t0
    tgt = work / "tgt"
    state_written = sorted(
        p.name for p in tgt.iterdir()
        if p.name.startswith("ulid_registry")) \
        if tgt.exists() else []
    print(json.dumps({"result": result,
                      "elapsed": round(elapsed, 3),
                      "target_state_files": state_written}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
