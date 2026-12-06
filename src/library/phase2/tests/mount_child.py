"""Child driver for P2-BK-01 case (8): runs INSIDE
`unshare -rm` (a real user+mount namespace) and performs
REAL mounts, then real publishes/restores against the
Phase 1 issuers. Prints one JSON result line.

Scenarios:
  diff_fs   : backup root is a tmpfs MOUNT POINT (different
              filesystem from the state dir on the home fs)
  bind      : backup root is a BIND MOUNT of a directory on
              another filesystem (same st_dev as its source,
              different mount from its parent path)
  probe_ro  : gen1 published on a tmpfs root; the root is
              then remounted READ-ONLY so the in-root
              rename probe must fail; publish must be refused
              BEFORE the witness is touched; after remounting
              rw, the retry must succeed (cases 8d/8e)
"""
import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parent.parent.parent / "phase1"))
import ulid_issuance  # noqa: E402


def _mount(args):
    proc = subprocess.run(["mount"] + args, capture_output=True,
                          text=True)
    if proc.returncode != 0:
        raise RuntimeError("mount %s failed: %s"
                           % (args, proc.stderr))


def _mount_id_for(path):
    """The mount ID of the mount containing `path`, read from
    /proc/self/mountinfo by longest mount-point prefix match
    (F057-05). Mount IDs identify MOUNTS; st_dev identifies
    filesystems. A bind mount shares its source's st_dev, so
    only the mount ID can state "same filesystem, different
    mount point"."""
    target = str(path)
    best = None
    with open("/proc/self/mountinfo") as f:
        for line in f:
            parts = line.split()
            if len(parts) < 5:
                continue
            mount_point = parts[4].replace("\\040", " ")
            if target == mount_point or \
                    target.startswith(mount_point + "/"):
                if best is None or len(mount_point) > len(best[1]):
                    best = (int(parts[0]), mount_point)
    return best[0] if best is not None else None


def _registry(src):
    reg = ulid_issuance.ULIDRegistry(src)
    return reg, ulid_issuance.MonotonicULIDIssuer(reg)


def _publish_and_restore(src, root):
    reg, issuer = _registry(src)
    first = issuer.issue()
    reg.create_backup(root)
    second = issuer.issue()
    reg.create_backup(root)
    gens = sorted(p.name for p in Path(root).iterdir()
                  if p.name.startswith("generation-"))
    tgt = Path(src).parent / "tgt"
    restored = ulid_issuance.ULIDRegistry.restore(tgt, root)
    return {"gens": gens,
            "current": (Path(root) / "CURRENT")
            .read_text().strip(),
            "restored_contains_first":
                restored.contains(first),
            "restored_contains_second":
                restored.contains(second)}


def main(argv):
    scenario = argv[1]
    base = Path(argv[2])
    src = base / "src"
    root = base / "backup"
    src.mkdir(parents=True, exist_ok=True)
    root.mkdir(parents=True, exist_ok=True)
    out = {"scenario": scenario}
    if scenario == "diff_fs":
        _mount(["-t", "tmpfs", "tmpfs", str(root)])
        out["root_dev"] = os.stat(root).st_dev
        out["src_dev"] = os.stat(src).st_dev
        out.update(_publish_and_restore(src, root))
    elif scenario == "bind":
        # The bind SOURCE lives on /tmp (tmpfs in this
        # container), the root PATH on the home filesystem:
        # st_dev(root) == st_dev(source) while the mount
        # differs from the root's parent path -- the exact
        # F028-01 configuration.
        import tempfile
        bind_src = Path(tempfile.mkdtemp(
            prefix="p2-bindsrc-", dir="/tmp"))
        _mount(["--bind", str(bind_src), str(root)])
        out["root_dev"] = os.stat(root).st_dev
        out["src_dev"] = os.stat(bind_src).st_dev
        out["parent_dev"] = os.stat(base).st_dev
        out["root_mount_id"] = _mount_id_for(root)
        out["parent_mount_id"] = _mount_id_for(base)
        out.update(_publish_and_restore(src, root))
        # The generations physically live in the bind source.
        out["gens_in_bind_src"] = sorted(
            p.name for p in bind_src.iterdir()
            if p.name.startswith("generation-"))
    elif scenario == "probe_ro":
        _mount(["-t", "tmpfs", "tmpfs", str(root)])
        reg, issuer = _registry(src)
        issuer.issue()
        reg.create_backup(root)
        witness = root.parent / (
            root.name + ".published-high-water.json")
        wit_before = witness.read_bytes()
        cur_before = (root / "CURRENT").read_bytes()
        _mount(["-o", "remount,ro,bind", str(root)])
        try:
            issuer.issue()
            reg.create_backup(root)
            out["refused"] = None
        except Exception as exc:
            out["refused"] = type(exc).__name__
        out["witness_unchanged"] = \
            witness.read_bytes() == wit_before
        out["current_unchanged"] = \
            (root / "CURRENT").read_bytes() == cur_before
        out["gens_while_ro"] = sorted(
            p.name for p in root.iterdir()
            if p.name.startswith("generation-"))
        _mount(["-o", "remount,rw,bind", str(root)])
        reg2, issuer2 = _registry(src)
        reg2.create_backup(root)
        out["retry_current"] = \
            (root / "CURRENT").read_text().strip()
        out["gens_after_retry"] = sorted(
            p.name for p in root.iterdir()
            if p.name.startswith("generation-"))
    else:
        out["error"] = "unknown scenario"
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
