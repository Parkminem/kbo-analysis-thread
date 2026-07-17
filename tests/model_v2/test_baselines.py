import unittest

from analysis_tools.model_v2.baselines import (
    FIXED_SCORE_FAMILY,
    build_non_market_baseline,
    baseline_run_means,
)


class NonMarketBaselineTest(unittest.TestCase):
    def test_runs_use_only_mean_season_rates_and_frozen_environment_adjustment(self):
        game = {
            "game_id": "20260701-LG-DOO",
            "baseline_inputs": {
                "home_scoring": 4.0,
                "home_allowance": 3.0,
                "away_scoring": 3.0,
                "away_allowance": 4.0,
                "home_environment_adjustment": 1.1,
                "away_environment_adjustment": 1.0,
                "same_day_result": {"home": 99},
                "odds": {"home": 1.2},
                "lineup": {"home": []},
                "starter": {"home": "late"},
                "bullpen": {"home": "late"},
            },
        }

        means = baseline_run_means(game)

        self.assertAlmostEqual(means["home"], 4.4)
        self.assertAlmostEqual(means["away"], 3.0)
        baseline = build_non_market_baseline(game)
        self.assertEqual(baseline["score_family"], FIXED_SCORE_FAMILY)
        self.assertEqual(
            set(baseline),
            {"score_family", "run_means", "win_probabilities", "total_distribution"},
        )
        self.assertNotIn("same_day_result", str(baseline))
        self.assertNotIn("odds", str(baseline))
        self.assertNotIn("lineup", str(baseline))
        self.assertNotIn("starter", str(baseline))
        self.assertNotIn("bullpen", str(baseline))

    def test_win_baseline_uses_the_same_fixed_score_family_as_runs(self):
        game = {
            "game_id": "20260701-LG-DOO",
            "baseline_inputs": {
                "home_scoring": 4.0,
                "home_allowance": 3.0,
                "away_scoring": 3.0,
                "away_allowance": 4.0,
            },
        }

        baseline = build_non_market_baseline(game)

        self.assertEqual(baseline["score_family"], FIXED_SCORE_FAMILY)
        self.assertAlmostEqual(
            sum(baseline["win_probabilities"].values()), 1.0, places=6
        )
        self.assertIn("tie", baseline["win_probabilities"])


if __name__ == "__main__":
    unittest.main()
