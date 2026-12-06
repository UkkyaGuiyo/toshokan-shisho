"""Child driver for P2-BK-04: concurrent first publication
by two different registries into one virgin root, an
external publish attempt into an owned root with crash
injection, and same-registry concurrent publishes.

Usage:
  bk04_child.py race <srcdir> <root> <gatefile>
  bk04_child.py external_crash <srcdir> <root> <boundary>
      boundary: snapshot | binding
  bk04_child.py same_registry <srcdir> <root> <gatefile>
Prints one JSON line: {"result": ..., "registry_id": ...}.
"""
import json
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parent.parent.parent / "phase1"))
import ulid_issuance as mod  # noqa: E402


def _wait_gate(gatefile):
    deadline = time.monotonic() + 60
    while not Path(gatefile).exists():
        if time.monotonic() > deadline:
            raise RuntimeError("gate never opened")
        time.sleep(0.02)


def main(argv):
    mode = argv[1]
    src, root = Path(argv[2]), Path(argv[3])
    reg = mod.ULIDRegistry(src)
    issuer = mod.MonotonicULIDIssuer(reg)
    issued = issuer.issue()
    registry_id = reg._verified_state()["registry_id"] \
        if hasattr(reg, "_verified_state") else None
    if mode == "race":
        _wait_gate(argv[4])
        try:
            reg.create_backup(root)
            result = "ok"
        except Exception as exc:
            result = type(exc).__name__
        print(json.dumps({"result": result,
                          "registry_id": registry_id,
                          "issued": issued}))
    elif mode == "same_registry":
        _wait_gate(argv[4])
        try:
            reg.create_backup(root)
            result = "ok"
        except Exception as exc:
            result = type(exc).__name__
        print(json.dumps({"result": result,
                          "registry_id": registry_id}))
    elif mode == "external_crash":
        boundary = argv[4]
        if boundary == "snapshot":
            reg.create_backup(
                root, _snapshot_hook=lambda: os._exit(97))
        elif boundary == "binding":
            cls = type(reg)
            cls._check_root_binding = \
                lambda *a, **k: os._exit(97)
            reg.create_backup(root)
        print(json.dumps({"result": "no_crash"}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
