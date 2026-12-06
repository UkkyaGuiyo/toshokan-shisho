"""Phase 2 lab: startup verification for restore residue
(P2-R3-05, design-review Q023-04; the receptacle for
Phase 1 OPEN_ISSUES item 26).

After a restore process dies mid-commit (os._exit / SIGKILL --
the in-process rollback never runs), the target directory can
hold a `.restore-stage-<pid>` staging directory. Startup
verification must:

  (1) detect and REPORT the residue;
  (2) never mistake it for stored data (journal / snapshot /
      marker);
  (3) Fail Closed when the placed file set and the anchor do
      not verify together;
  (4) never delete the residue without human confirmation
      (this checker only reads);
  (5) distinguish RECOVERABLE (the placed set verifies in
      full: the restore either never touched the live files
      or completed; residue is inert) from UNRECOVERABLE
      (verification fails: restore must be re-run or the
      state recovered from backup by a human decision).

Verification = constructing the Phase 1 registry/issuer on
the target, which performs full journal/snapshot/marker/
anchor verification, plus a liveness probe (contains() /
a read API) which runs the journal-verified read path.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent
                       / "phase1"))


def check_restore_residue(issuer_cls, directory, anchor_path,
                          probe=None):
    """Returns a report dict:
    {"residue": [names], "verifies": bool, "error": str|None,
     "classification": "no_residue"|"recoverable"|
                       "unrecoverable",
     "residue_still_present": bool}
    `probe` is an optional callable(instance) exercising a
    journal-verified read; an exception from it counts as a
    verification failure.
    """
    directory = Path(directory)
    residue = sorted(
        p.name for p in directory.iterdir()
        if p.is_dir() and p.name.startswith(".restore-stage-")) \
        if directory.exists() else []
    verifies, error = True, None
    instance = None
    try:
        instance = issuer_cls(directory, anchor_path) \
            if anchor_path is not None else issuer_cls(directory)
        if probe is not None:
            probe(instance)
    except Exception as exc:  # Fail Closed verdict, not a crash
        verifies, error = False, "%s: %s" % (type(exc).__name__,
                                             exc)
    if not residue:
        classification = "no_residue"
    elif verifies:
        classification = "recoverable"
    else:
        classification = "unrecoverable"
    return {
        "residue": residue,
        "verifies": verifies,
        "error": error,
        "classification": classification,
        "residue_still_present": all(
            (directory / name).exists() for name in residue),
        "instance": instance,
    }
