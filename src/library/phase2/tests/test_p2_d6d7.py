"""D6/D7 measurement PREPARATION: harness mechanics on a
synthetic corpus only (d6_d7_measurement_plan.md).

Verified here:
  * the corpus generator produces the plan's shape
    (41 stored-route + 189 in_place-route files);
  * measure_d6 reports the two routes SEPARATELY with all
    required items (total time, max single time + locator +
    size, CPU load, size distribution, peak RSS);
  * the harness REFUSES the real corpus (~/memory/**,
    ~/MEMORY.md) -- real measurement needs the user's
    separate approval;
  * the D7 tracker carries the DECLARED period
    (14 consecutive days) and records a growth series
    without pruning anything.
The real D6/D7 measurements are NOT run here.
"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import d6d7_harness as harness  # noqa: E402


class D6HarnessTest(unittest.TestCase):
    def test_synthetic_dry_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = harness.generate_synthetic_corpus(tmp)
            self.assertEqual(len(manifest["stored"]), 41)
            self.assertEqual(len(manifest["in_place"]), 189)
            result = harness.measure_d6(manifest)
            self.assertEqual(result["data"], "SYNTHETIC")
            for route_name in ("stored_route",
                               "in_place_route"):
                route = result[route_name]
                self.assertEqual(route["count"],
                                 41 if route_name ==
                                 "stored_route" else 189)
                for key in ("total_wall_seconds",
                            "cpu_seconds", "cpu_load_ratio",
                            "total_bytes", "max_bytes",
                            "median_bytes",
                            "max_single_seconds",
                            "max_single_locator",
                            "max_single_bytes",
                            "peak_rss_kb_after"):
                    self.assertIn(key, route)
                self.assertGreater(route["total_bytes"], 0)
                self.assertGreaterEqual(
                    route["max_single_seconds"], 0)
            # Routes are separate objects with separate
            # numbers (never merged into one figure).
            self.assertIsNot(result["stored_route"],
                             result["in_place_route"])

    def test_real_corpus_refused(self):
        real = Path.home() / "memory"
        if real.exists():
            sample = next(real.rglob("*.md"), None)
            if sample is not None:
                with self.assertRaises(RuntimeError):
                    harness._measure_route([str(sample)],
                                           "in_place")
        with self.assertRaises(RuntimeError):
            harness._guard_not_real(
                [str(Path.home() / "MEMORY.md")])


class D7HarnessTest(unittest.TestCase):
    def test_declared_period_and_growth_series(self):
        self.assertEqual(harness.D7_PERIOD_DAYS, 14)
        report = harness.synthetic_d7_dry_run(days=3,
                                               records=5)
        self.assertEqual(report["period_days_declared"], 14)
        self.assertEqual(report["days_recorded"], 4)
        self.assertEqual(report["total_versions_start"], 5)
        self.assertEqual(report["total_versions_end"], 20)
        self.assertGreater(report["total_bytes_end"],
                           report["total_bytes_start"])
        # The estimate/measurement distinction note is part
        # of the report (plan 2.1).
        self.assertIn("estimate", report["note"])


if __name__ == "__main__":
    unittest.main()
