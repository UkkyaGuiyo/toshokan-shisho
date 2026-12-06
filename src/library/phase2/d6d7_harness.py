"""Phase 2 lab: D6 / D7 measurement harness -- PREPARATION
and SYNTHETIC dry runs only.

Per d6_d7_measurement_plan.md:

  D6 (hash-check interval): the stored route (41 daily-log
  class records) and the in_place route (189 person/group
  class records) are measured SEPARATELY and reported with
  per-route breakdowns -- never as one merged number. Items:
  per-route total wall time, max single-file time (with the
  target's locator and size), CPU load (process user+system /
  wall), size distribution (total / max / median). The plan's
  section 1.2 addition (review R29 5.1) also requires the maximum
  file size and the peak read memory, feeding her F033-01
  ruling on read_consistency memory caps -- the harness
  records peak RSS around each route's pass.

  D7 (version-retention cap): the measurement period is
  DECLARED IN ADVANCE as 14 consecutive days from first
  storage (plan section 2.1, review R21 condition) and is a
  constant of this harness (D7_PERIOD_DAYS). Items: version
  growth per record over the period, bytes per version,
  total storage growth time series. Until measurement
  completes, ALL versions are kept (no cap is applied).

REAL-DATA GUARD: this harness refuses to run against the
real corpus (~/MEMORY.md, ~/memory/**). Real measurement
needs the user's separate explicit approval, which is still
pending; everything here runs on a generated synthetic
corpus and labels its output SYNTHETIC.
"""
import hashlib
import json
import os
import random
import resource
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent
                       / "phase1"))
from read_consistency import read_consistent, read_hash  # noqa: E402

D7_PERIOD_DAYS = 14  # declared in d6_d7_measurement_plan.md 2.1

_REAL_ROOTS = [Path.home() / "memory",
               Path.home() / "MEMORY.md"]


def _guard_not_real(paths):
    for p in paths:
        rp = Path(os.path.realpath(p))
        for root in _REAL_ROOTS:
            if rp == root or root in rp.parents:
                raise RuntimeError(
                    "REFUSED: %s is inside the real corpus "
                    "(%s). Real-data measurement needs the "
                    "user's separate explicit approval, still "
                    "pending." % (rp, root))


def generate_synthetic_corpus(base, stored_count=41,
                              in_place_count=189, seed=1234567):
    """Deterministic synthetic corpus with the plan's shape:
    `stored_count` stored-route files and `in_place_count`
    in_place-route files. Sizes are drawn from a fixed-seed
    lognormal-ish distribution resembling text records
    (hundreds of bytes to ~1.5 MB). Returns a manifest dict.
    """
    base = Path(base)
    stored_dir = base / "stored"
    live_dir = base / "live"
    stored_dir.mkdir(parents=True, exist_ok=True)
    live_dir.mkdir(parents=True, exist_ok=True)
    rng = random.Random(seed)
    manifest = {"stored": [], "in_place": []}

    def body(target_size, tag):
        # Deterministic pseudo-text of roughly target_size.
        chunk = ("[%s] synthetic record line, no real data.\n"
                 % tag).encode("utf-8")
        reps = max(1, target_size // len(chunk))
        return chunk * reps

    for i in range(stored_count):
        size = int(rng.lognormvariate(9.5, 1.1))
        data = body(size, "stored-%03d" % i)
        p = stored_dir / ("daily-log-synth-%03d.md" % i)
        p.write_bytes(data)
        manifest["stored"].append(str(p))
    for i in range(in_place_count):
        size = int(rng.lognormvariate(8.6, 1.0))
        data = body(size, "person-%03d" % i)
        p = live_dir / ("person-synth-%03d.md" % i)
        p.write_bytes(data)
        manifest["in_place"].append(str(p))
    return manifest


def _peak_rss_kb():
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss


def _measure_route(paths, mode):
    """One route's D6 pass. mode 'stored': plain read + hash
    of the storage-layer copy. mode 'in_place': the D5
    consistent-read path (read_consistent) + hash."""
    _guard_not_real(paths)
    per_file = []
    rss_before = _peak_rss_kb()
    cpu0 = time.process_time()
    wall0 = time.perf_counter()
    for p in paths:
        t0 = time.perf_counter()
        if mode == "in_place":
            result = read_consistent(p)
            if result.status != "OK":
                raise RuntimeError(
                    "in_place read of %s returned %s"
                    % (p, result.status))
            digest = result.sha256
        else:
            # F057-03 (class J): the storage-layer copies are
            # measured through the capped hash-only path, not
            # a direct read.
            result = read_hash(p)
            if result.status != "OK":
                raise RuntimeError(
                    "stored read of %s returned %s"
                    % (p, result.status))
            digest = result.sha256
        dt = time.perf_counter() - t0
        per_file.append({"locator": str(p),
                         "bytes": os.path.getsize(p),
                         "seconds": dt, "sha256": digest})
    wall = time.perf_counter() - wall0
    cpu = time.process_time() - cpu0
    sizes = [f["bytes"] for f in per_file]
    slowest = max(per_file, key=lambda f: f["seconds"])
    return {
        "route": mode,
        "count": len(per_file),
        "total_wall_seconds": wall,
        "cpu_seconds": cpu,
        "cpu_load_ratio": (cpu / wall) if wall > 0 else None,
        "total_bytes": sum(sizes),
        "max_bytes": max(sizes),
        "median_bytes": statistics.median(sizes),
        "max_single_seconds": slowest["seconds"],
        "max_single_locator": slowest["locator"],
        "max_single_bytes": slowest["bytes"],
        "peak_rss_kb_before": rss_before,
        "peak_rss_kb_after": _peak_rss_kb(),
        "per_file": per_file,
    }


def measure_d6(corpus_manifest):
    """D6 dry-run measurement. Routes are measured and
    reported SEPARATELY (review R21 condition)."""
    return {
        "kind": "D6",
        "data": "SYNTHETIC",
        "stored_route": _measure_route(
            corpus_manifest["stored"], "stored"),
        "in_place_route": _measure_route(
            corpus_manifest["in_place"], "in_place"),
    }


class D7GrowthTracker:
    """D7: records the version-growth time series of a
    storage layer over the DECLARED period
    (D7_PERIOD_DAYS = 14 consecutive days from first
    storage). A snapshot maps record_id -> [(revision,
    bytes), ...]. The tracker never prunes anything:
    until measurement completes, ALL versions are kept
    (review R17 section 7)."""

    def __init__(self):
        self.period_days = D7_PERIOD_DAYS
        self.series = []

    def snapshot(self, day_index, versions):
        total_versions = sum(len(v) for v in versions.values())
        total_bytes = sum(b for v in versions.values()
                          for _, b in v)
        per_record = {
            rid: {"versions": len(v),
                  "bytes": sum(b for _, b in v),
                  "max_version_bytes":
                      max([b for _, b in v], default=0)}
            for rid, v in versions.items()}
        row = {"day": day_index,
               "total_versions": total_versions,
               "total_bytes": total_bytes,
               "per_record": per_record}
        self.series.append(row)
        return row

    def report(self):
        if not self.series:
            return {"kind": "D7", "data": "SYNTHETIC",
                    "period_days_declared": self.period_days,
                    "series": []}
        first, last = self.series[0], self.series[-1]
        return {
            "kind": "D7",
            "data": "SYNTHETIC",
            "period_days_declared": self.period_days,
            "days_recorded": len(self.series),
            "total_versions_start": first["total_versions"],
            "total_versions_end": last["total_versions"],
            "total_bytes_start": first["total_bytes"],
            "total_bytes_end": last["total_bytes"],
            "note": "Values over a shorter synthetic run are "
                    "recorded as measured; any annual "
                    "projection must be labelled an estimate "
                    "based on the declared period, never "
                    "merged with measured values (plan 2.1).",
            "series": self.series,
        }


def synthetic_d7_dry_run(days=3, records=5, seed=7):
    """A short synthetic D7 dry run proving the tracker
    mechanics: each simulated day adds one new version to
    each daily-log-class record. NOT the real 14-day
    measurement (that runs on the real storage layer once
    first storage happens, under the user's approval)."""
    rng = random.Random(seed)
    tracker = D7GrowthTracker()
    versions = {("synth-log-%02d" % i): [(1, int(
        rng.lognormvariate(9.0, 0.8)))] for i in range(records)}
    tracker.snapshot(0, versions)
    for day in range(1, days + 1):
        for rid in versions:
            rev = versions[rid][-1][0] + 1
            versions[rid].append(
                (rev, int(rng.lognormvariate(9.0, 0.8))))
        tracker.snapshot(day, versions)
    return tracker.report()


if __name__ == "__main__":
    import tempfile
    out = {}
    with tempfile.TemporaryDirectory() as tmp:
        manifest = generate_synthetic_corpus(tmp)
        out["d6"] = measure_d6(manifest)
        # Strip per-file detail for the console summary.
        for route in ("stored_route", "in_place_route"):
            out["d6"][route] = {
                k: v for k, v in out["d6"][route].items()
                if k != "per_file"}
    out["d7"] = synthetic_d7_dry_run()
    print(json.dumps(out, ensure_ascii=False, indent=1))
