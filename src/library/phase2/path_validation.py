"""Phase 2 lab: allowed-root path validation bound to the
Phase 1 D5 read (R017-04, supplement section 5.3).

The call path under test in P2-R4-01..06 is exactly:

    validate_allowed_path(path, roots)
        -> real-path containment check (after symlink
           resolution) + the target file's (st_dev, st_ino)
           identity
    read_consistent(path, expected_identity=identity)
        -> Phase 1's D5 reader refuses a file whose opened
           identity differs from the validated one BEFORE any
           byte is read, detects mid-read replacement, and
           returns STALE / UNAVAILABLE instead of ever
           presenting an unvalidated body as confirmed.

read_consistent() itself is deliberately NOT a path-policy
enforcement point (its caller contract says so); THIS module
is the enforcement point, and expected_identity is the
mechanical binding between the two.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent
                       / "phase1"))
from read_consistency import read_consistent  # noqa: E402


class PathRefusedError(RuntimeError):
    """The path's real location is outside every allowed
    root, or the target does not exist."""


def validate_allowed_path(path, allowed_roots):
    """Resolve symlinks and require containment in one of the
    allowed roots. Returns {"path", "real_path", "identity"}
    where identity is the resolved target's (st_dev, st_ino)
    at validation time."""
    real = os.path.realpath(path)
    for root in allowed_roots:
        rroot = os.path.realpath(root)
        if real == rroot or real.startswith(rroot + os.sep):
            try:
                st = os.stat(real)
            except OSError as exc:
                raise PathRefusedError(
                    "target %s (from %s) cannot be stat'ed: %s"
                    % (real, path, exc))
            return {"path": str(path), "real_path": real,
                    "identity": (st.st_dev, st.st_ino)}
    raise PathRefusedError(
        "real path %s (from %s) is outside all allowed roots "
        "%s" % (real, path, [str(r) for r in allowed_roots]))


def validate_and_read(path, allowed_roots, parse=None,
                      _after_validation_hook=None,
                      _between_reads_hook=None):
    """The full R017-04 call path. Returns (validation,
    ConsistentRead). The hooks are test-only seams: the
    after-validation hook fires in the exact window her
    P2-R4-03 swap lives in (validation done, open not yet
    done); the between-reads hook is forwarded to
    read_consistent for the mid-read swaps of P2-R4-04/06.
    """
    validation = validate_allowed_path(path, allowed_roots)
    if _after_validation_hook is not None:
        _after_validation_hook()
    result = read_consistent(
        path, parse=parse,
        between_reads_hook=_between_reads_hook,
        expected_identity=validation["identity"])
    return validation, result
