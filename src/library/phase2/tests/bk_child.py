"""Child-process driver for Phase 2 backup tests (P2-BK-*).

Each invocation is ONE real process performing ONE role:
setup / publish / publish_crash / attempt_restore /
attempt_publish / restore. Outcomes are printed as one JSON
line on stdout: {"result": "ok", ...} or
{"result": "<ExceptionClassName>", "detail": ...}.

Crash boundaries for publish_crash (os._exit(97) -- a real
process death; no finally cleanup runs):
  snapshot     : _snapshot_hook (snapshot taken, publish not
                 begun; no staging exists)
  stage_created: patched os.mkdir exits right after the
                 .backup-stage-* directory is created
  stage_written: patched _validate_backup_components exits
                 before validating (staging fully written)
  pre_witness  : patched _write_high_water exits before the
                 witness is written (staging validated)
  witness      : _witness_hook (witness updated, rename not
                 done) -- P2-BK-01 boundary (2a)
  publish      : _publish_hook (generation placed, CURRENT
                 not updated) -- P2-BK-01 boundary (2b)
"""
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parent.parent.parent / "phase1"))

import revision_issuance  # noqa: E402
import ulid_issuance  # noqa: E402

EXIT_CRASH = 97


def _make(kind, srcdir):
    if kind == "ulid":
        registry = ulid_issuance.ULIDRegistry(srcdir)
        return registry, ulid_issuance.MonotonicULIDIssuer(
            registry), ulid_issuance
    issuer = revision_issuance.StoredRevisionIssuer(srcdir)
    return issuer, issuer, revision_issuance


def _issue(kind, handle, n, offset=0):
    issued = []
    for i in range(n):
        if kind == "ulid":
            issued.append(handle.issue())
        else:
            issued.append(handle.issue("rec-%d" % (offset + i)))
    return issued


def _out(obj):
    print(json.dumps(obj))
    sys.stdout.flush()


def _exc(exc):
    return {"result": type(exc).__name__,
            "detail": str(exc)[:400]}


def main(argv):
    cmd = argv[1]
    kind = argv[2]
    module = ulid_issuance if kind == "ulid" \
        else revision_issuance

    if cmd == "setup":
        srcdir, root = Path(argv[3]), Path(argv[4])
        n_issue, n_backups = int(argv[5]), int(argv[6])
        registry, handle, _ = _make(kind, srcdir)
        issued = _issue(kind, handle, n_issue)
        for _ in range(n_backups):
            handle.create_backup(root) if kind != "ulid" else \
                registry.create_backup(root)
        _out({"result": "ok", "issued": issued})
        return 0

    if cmd in ("publish", "attempt_publish"):
        srcdir, root = Path(argv[3]), Path(argv[4])
        extra = int(argv[5]) if len(argv) > 5 else 0
        registry, handle, _ = _make(kind, srcdir)
        try:
            _issue(kind, handle, extra)
            if kind == "ulid":
                registry.create_backup(root)
                residue = list(registry.last_backup_residue)
            else:
                handle.create_backup(root)
                residue = list(handle.last_backup_residue)
            _out({"result": "ok", "residue": residue})
        except Exception as exc:
            _out(_exc(exc))
        return 0

    if cmd == "publish_crash":
        srcdir, root = Path(argv[3]), Path(argv[4])
        boundary = argv[5]
        registry, handle, _ = _make(kind, srcdir)
        _issue(kind, handle, 1)
        exit97 = lambda *a, **k: os._exit(EXIT_CRASH)  # noqa
        hooks = {}
        if boundary == "snapshot":
            hooks["_snapshot_hook"] = exit97
        elif boundary == "witness":
            hooks["_witness_hook"] = exit97
        elif boundary == "publish":
            hooks["_publish_hook"] = exit97
        elif boundary == "pre_witness":
            cls = type(registry) if kind == "ulid" \
                else type(handle)
            cls._write_high_water = exit97
        elif boundary == "stage_created":
            real_mkdir = os.mkdir

            def mkdir_and_die(name, *a, **k):
                result = real_mkdir(name, *a, **k)
                if isinstance(name, str) and \
                        name.startswith(".backup-stage"):
                    os._exit(EXIT_CRASH)
                return result
            os.mkdir = mkdir_and_die
        elif boundary == "stage_written":
            # _validate_backup_components is called FIRST on
            # the existing published set (during the load)
            # and SECOND on the freshly written staging.
            # Die on the second call: staging fully written,
            # its validation not yet run.
            cls = type(registry) if kind == "ulid" \
                else type(handle)
            original = cls._validate_backup_components
            calls = {"n": 0}

            def counting_validate(self, *a, **k):
                calls["n"] += 1
                if calls["n"] >= 2:
                    os._exit(EXIT_CRASH)
                return original(self, *a, **k)
            cls._validate_backup_components = counting_validate
        else:
            _out({"result": "bad_boundary"})
            return 2
        if kind == "ulid":
            registry.create_backup(root, **hooks)
        else:
            handle.create_backup(root, **hooks)
        _out({"result": "no_crash"})
        return 0

    if cmd in ("restore", "attempt_restore"):
        tgtdir, root = Path(argv[3]), Path(argv[4])
        cls = module.ULIDRegistry if kind == "ulid" else \
            module.StoredRevisionIssuer
        try:
            restored = cls.restore(tgtdir, root)
            residue = list(getattr(restored, "backup_residue",
                                   []) or [])
            _out({"result": "ok", "residue": residue})
        except Exception as exc:
            _out(_exc(exc))
        return 0

    _out({"result": "bad_command"})
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
