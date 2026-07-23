from __future__ import annotations

import time
import unittest

from tests.pregame_pipeline.test_golden_20260723 import (
    run_golden_fixture,
    warm_golden_cache,
)


class PregamePerformanceTest(unittest.TestCase):
    def test_warm_fixture_finalize_is_under_fifteen_seconds(self):
        warm_golden_cache()
        started = time.perf_counter()
        result = run_golden_fixture(
            "2026-07-23", verify_full_recompute=False
        )
        elapsed = time.perf_counter() - started
        self.assertLess(elapsed, 15.0)
        self.assertEqual(
            result.counts,
            {"completed": 4, "blocked": 0, "partial": 0},
        )
        self.assertEqual(result.v2_counts["projected"], 4)
        self.assertEqual(result.v2_counts["blocked"], 0)
        self.assertEqual(result.metrics["v2_baseball_recomputes"], 0)
        self.assertEqual(result.metrics["visual_player_recomputes"], 0)
        self.assertEqual(result.metrics["parity_response_recomputes"], 0)
        self.assertEqual(result.metrics["cache"]["response_misses"], 0)

    def test_market_only_change_skips_baseball_work(self):
        baseline = run_golden_fixture("2026-07-23")
        changed = run_golden_fixture(
            "2026-07-23", market_total_delta=0.5
        )
        self.assertEqual(
            baseline.counts,
            {"completed": 4, "blocked": 0, "partial": 0},
        )
        self.assertEqual(baseline.v2_counts["projected"], 4)
        self.assertEqual(baseline.v2_counts["blocked"], 0)
        self.assertEqual(
            changed.counts,
            {"completed": 4, "blocked": 0, "partial": 0},
        )
        self.assertEqual(changed.v2_counts["projected"], 4)
        self.assertEqual(changed.v2_counts["blocked"], 0)
        self.assertNotEqual(
            baseline.threshold_hashes, changed.threshold_hashes
        )
        self.assertEqual(baseline.baseball_hashes, changed.baseball_hashes)
        self.assertEqual(changed.metrics["visual_player_recomputes"], 0)
        self.assertEqual(changed.metrics["parity_response_recomputes"], 0)
        self.assertEqual(changed.metrics["v2_baseball_recomputes"], 0)


if __name__ == "__main__":
    unittest.main()
