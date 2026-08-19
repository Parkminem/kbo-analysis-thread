import copy
import json
from datetime import date
from pathlib import Path
import unittest

from analysis_tools.model_v2.features import (
    build_lineup_features,
    build_matchup_response,
    build_recency_features,
    normalize_visual_responses,
    shrink_rate,
)


FIXTURE = Path(__file__).parents[1] / "fixtures" / "model_v2" / "lineup_features.json"


def fixture():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


class FeatureQualityTest(unittest.TestCase):
    def test_empirical_bayes_uses_actual_opportunities_and_neutralizes_missing_sample(self):
        small = shrink_rate(observed=0.600, opportunities=5, league_rate=0.260, prior_strength=40)
        large = shrink_rate(observed=0.600, opportunities=200, league_rate=0.260, prior_strength=40)

        self.assertLess(small.adjusted, 0.31)
        self.assertGreater(large.adjusted, 0.52)
        self.assertEqual(small.opportunities, 5)
        self.assertEqual(large.opportunities, 200)

        missing = shrink_rate(observed=0.600, opportunities=None, league_rate=0.260, prior_strength=40)
        self.assertEqual(missing.adjusted, 0.260)
        self.assertEqual(missing.opportunities, 0)
        self.assertEqual(missing.confidence, 0.0)
        self.assertEqual(missing.source, "league_prior")

    def test_visual_response_rows_keep_every_pitch_and_velocity_boundary(self):
        row = fixture()["visual_row"]

        normalized = normalize_visual_responses(row)

        self.assertEqual(
            [(item["pitch_type"], item["avg"], item["opportunities"]) for item in normalized["pitch_responses"]],
            [("forkball", 0.333, 12), ("sweeper", 0.250, 8), ("unknown-spin", 0.667, 3)],
        )
        self.assertEqual(
            [(item["velocity_band"], item["avg"], item["opportunities"]) for item in normalized["velocity_responses"]],
            [("130-139", 0.300, 10), ("140-149", 0.286, 14), ("150+", 0.200, 5)],
        )
        self.assertEqual(set(normalized["pitch_responses"][0]), {"pitch_type", "avg", "opportunities"})
        self.assertEqual(set(normalized["velocity_responses"][0]), {"velocity_band", "avg", "opportunities"})

    def test_pitch_and_velocity_are_one_correlated_matchup_response_family(self):
        family = build_matchup_response(
            fixture()["visual_row"], league_rate=0.260, prior_strength=40
        )

        self.assertEqual(family["family"], "matchup_response")
        self.assertEqual(family["opportunities"], {"pitch": 23, "velocity": 29})
        self.assertEqual(family["pitch"]["forkball"]["opportunities"], 12)
        self.assertEqual(family["velocity"]["140-149"]["opportunities"], 14)
        self.assertIn("adjusted", family)
        self.assertNotIn("pitch_contribution", family)
        self.assertNotIn("velocity_contribution", family)

    def test_recency_emits_one_season_baseline_and_one_ewma_residual(self):
        data = fixture()

        result = build_recency_features(
            season=data["season"],
            windows=data["windows"],
            half_life_days=14,
            minimum_opportunities=10,
        )

        self.assertEqual(result["season_baseline"], data["season"]["rate"])
        self.assertGreater(result["ewma_residual"], 0)
        self.assertGreater(result["opportunities"], 0)
        self.assertGreaterEqual(result["uncertainty"], 0)
        self.assertFalse(result["three_day_sample_eligible"])
        self.assertFalse(result["three_day_model_eligible"])
        self.assertFalse(result["three_day_cold_suppressed"])
        self.assertIn("three_day_descriptive", result)
        for nested_window in ("30d", "14d", "7d", "3d"):
            self.assertNotIn(nested_window, result)

        changed = copy.deepcopy(data["windows"])
        changed["3d"]["rate"] = 0.01
        self.assertEqual(
            result["ewma_residual"],
            build_recency_features(
                season=data["season"],
                windows=changed,
                half_life_days=14,
                minimum_opportunities=10,
            )["ewma_residual"],
        )

    def test_isolated_sample_eligible_three_day_cold_is_suppressed(self):
        result = build_recency_features(
            season={"rate": 0.300, "opportunities": 300},
            windows={"3d": {"rate": 0.200, "opportunities": 20}},
            half_life_days=14,
            minimum_opportunities=20,
        )

        self.assertTrue(result["three_day_sample_eligible"])
        self.assertFalse(result["three_day_model_eligible"])
        self.assertTrue(result["three_day_cold_suppressed"])
        self.assertFalse(result["three_day_descriptive"]["model_eligible"])
        self.assertEqual(result["ewma_residual"], 0.0)
        self.assertEqual(result["opportunities"], 0)

    def test_non_three_day_weighted_cold_confirms_three_day_cold(self):
        result = build_recency_features(
            season={"rate": 0.300, "opportunities": 300},
            windows={
                "14d": {"rate": 0.200, "opportunities": 60},
                "7d": {"rate": 0.400, "opportunities": 10},
                "3d": {"rate": 0.200, "opportunities": 20},
            },
            half_life_days=14,
            minimum_opportunities=20,
        )

        self.assertTrue(result["three_day_sample_eligible"])
        self.assertTrue(result["three_day_model_eligible"])
        self.assertFalse(result["three_day_cold_suppressed"])
        self.assertTrue(result["three_day_descriptive"]["model_eligible"])
        self.assertLess(result["ewma_residual"], 0.0)
        self.assertEqual(result["opportunities"], 90)

    def test_three_day_below_minimum_is_not_sample_eligible_or_suppressed(self):
        result = build_recency_features(
            season={"rate": 0.300, "opportunities": 300},
            windows={
                "14d": {"rate": 0.350, "opportunities": 40},
                "3d": {"rate": 0.200, "opportunities": 19},
            },
            half_life_days=14,
            minimum_opportunities=20,
        )

        self.assertFalse(result["three_day_sample_eligible"])
        self.assertFalse(result["three_day_model_eligible"])
        self.assertFalse(result["three_day_cold_suppressed"])
        self.assertEqual(result["opportunities"], 40)

    def test_non_three_day_rate_equal_to_season_does_not_confirm_cold(self):
        result = build_recency_features(
            season={"rate": 0.300, "opportunities": 300},
            windows={
                "14d": {"rate": 0.300, "opportunities": 40},
                "3d": {"rate": 0.200, "opportunities": 20},
            },
            half_life_days=14,
            minimum_opportunities=20,
        )

        self.assertTrue(result["three_day_sample_eligible"])
        self.assertFalse(result["three_day_model_eligible"])
        self.assertTrue(result["three_day_cold_suppressed"])
        self.assertEqual(result["ewma_residual"], 0.0)
        self.assertEqual(result["opportunities"], 40)

    def test_multi_window_weighted_equality_does_not_confirm_cold(self):
        result = build_recency_features(
            season={"rate": 0.300, "opportunities": 300},
            windows={
                "older_a": {
                    "rate": 0.600,
                    "opportunities": 27,
                    "days_ago": 0,
                },
                "older_b": {
                    "rate": 0.210,
                    "opportunities": 90,
                    "days_ago": 0,
                },
                "3d": {"rate": 0.200, "opportunities": 20},
            },
            half_life_days=14,
            minimum_opportunities=20,
        )

        self.assertTrue(result["three_day_sample_eligible"])
        self.assertFalse(result["three_day_model_eligible"])
        self.assertTrue(result["three_day_cold_suppressed"])
        self.assertEqual(result["opportunities"], 117)

    def test_direct_recency_accepts_canonical_three_day_aliases(self):
        for label in ("3_day", "three-day", "three_day", "three days"):
            with self.subTest(label=label):
                result = build_recency_features(
                    season={"rate": 0.300, "opportunities": 300},
                    windows={label: {"rate": 0.200, "opportunities": 20}},
                    half_life_days=14,
                    minimum_opportunities=20,
                )

                self.assertTrue(result["three_day_sample_eligible"])
                self.assertFalse(result["three_day_model_eligible"])
                self.assertTrue(result["three_day_cold_suppressed"])

    def test_direct_recency_rejects_duplicate_canonical_windows_in_any_order(self):
        row = {"rate": 0.300, "opportunities": 20}
        for aliases in (("3d", "three_day"), ("14d", "14_day")):
            for labels in (aliases, tuple(reversed(aliases))):
                with self.subTest(labels=labels):
                    with self.assertRaisesRegex(
                        ValueError, "window labels must be unique"
                    ):
                        build_recency_features(
                            season={"rate": 0.300, "opportunities": 300},
                            windows={label: row for label in labels},
                            half_life_days=14,
                            minimum_opportunities=20,
                        )

    def test_three_day_rate_equal_to_season_remains_modeled(self):
        result = build_recency_features(
            season={"rate": 0.300, "opportunities": 300},
            windows={
                "14d": {"rate": 0.350, "opportunities": 40},
                "3d": {"rate": 0.300, "opportunities": 20},
            },
            half_life_days=14,
            minimum_opportunities=20,
        )

        self.assertTrue(result["three_day_sample_eligible"])
        self.assertTrue(result["three_day_model_eligible"])
        self.assertFalse(result["three_day_cold_suppressed"])
        self.assertEqual(result["opportunities"], 60)

    def test_lineup_views_share_expected_pa_weights_and_keep_concentration_separate(self):
        data = fixture()
        result = build_lineup_features(
            data["lineup"], league_rate=0.260, prior_strength=40
        )

        weights = result["expected_pa_weights"]
        self.assertAlmostEqual(sum(weights.values()), 1.0)
        self.assertGreater(weights["1"], weights["2"])
        self.assertGreater(weights["2"], weights["3"])
        self.assertEqual(result["full_lineup"]["expected_pa"], sum(data["expected_pa"]))
        self.assertEqual(
            result["top_six"]["expected_pa"], sum(data["expected_pa"][:6])
        )
        self.assertIn("dispersion", result["concentration"])
        self.assertIn("top_two_contribution_share", result["concentration"])
        self.assertNotIn("dispersion", result["full_lineup"])
        self.assertNotIn("top_two_contribution_share", result["full_lineup"])
        self.assertTrue(all("matchup_response" in batter for batter in result["batters"]))
        self.assertTrue(all("pitch_avg" not in batter and "velocity_avg" not in batter for batter in result["batters"]))

    def test_odds_fields_do_not_change_the_baseball_feature_dictionary(self):
        data = fixture()
        with_odds = copy.deepcopy(data["lineup"])
        for row in with_odds:
            row["odds"] = {"moneyline": -135, "total": 8.5}
            row["line_movement"] = {"opening": 8.0, "current": 8.5}

        base = build_lineup_features(data["lineup"], league_rate=0.260, prior_strength=40)
        changed = build_lineup_features(with_odds, league_rate=0.260, prior_strength=40)
        self.assertEqual(base, changed)


if __name__ == "__main__":
    unittest.main()
