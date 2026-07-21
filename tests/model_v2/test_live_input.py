import copy
import unittest

from analysis_tools.model_v2.live_input import LiveInputError, compile_offense
from tests.model_v2.live_test_support import (
    batting_cycle,
    final_lineup,
    fitted_priors,
    hitter_profiles,
    live_config,
    visual_players,
)


class LiveOffenseInputTest(unittest.TestCase):
    def test_matchup_response_is_owned_once_by_offense(self):
        result = compile_offense(
            final_lineup(),
            hitter_profiles(),
            visual_players(high_response=True),
            batting_cycle(),
            fitted_priors(),
            live_config(),
        )

        self.assertGreater(
            result.simulation["damage_mean"],
            result.detail["baseline_damage_mean"],
        )
        self.assertEqual(result.detail["response_owner"], "offense")
        self.assertNotIn(
            "pitch_response_adjustment",
            result.detail["starter_opponent_baseline"],
        )

    def test_seven_profiles_pass_with_neutral_missing_rows_but_six_block(self):
        seven = compile_offense(
            final_lineup(),
            hitter_profiles(count=7),
            {},
            batting_cycle(),
            fitted_priors(),
            live_config(),
        )

        self.assertIn("partial_hitter_profiles:7/9", seven.quality_flags)
        with self.assertRaisesRegex(LiveInputError, "hitter profile coverage"):
            compile_offense(
                final_lineup(),
                hitter_profiles(count=6),
                {},
                batting_cycle(),
                fitted_priors(),
                live_config(),
            )

    def test_cycle_uses_one_residual_not_sum_of_nested_windows(self):
        rising = {
            "team_id": "AWAY",
            "overall": {
                "season": {
                    "plate_appearances": 320,
                    "traffic_rate": 0.330,
                    "damage_rate": 0.390,
                },
                "month": {
                    "plate_appearances": 120,
                    "traffic_rate": 0.390,
                    "damage_rate": 0.470,
                },
                "week": {
                    "plate_appearances": 45,
                    "traffic_rate": 0.420,
                    "damage_rate": 0.520,
                },
                "3_day": {
                    "plate_appearances": 12,
                    "traffic_rate": 0.460,
                    "damage_rate": 0.580,
                },
            },
            "opposing_hand": {
                "season": {
                    "plate_appearances": 90,
                    "traffic_rate": 0.350,
                    "damage_rate": 0.410,
                },
                "month": {
                    "plate_appearances": 38,
                    "traffic_rate": 0.430,
                    "damage_rate": 0.540,
                },
                "week": {
                    "plate_appearances": 22,
                    "traffic_rate": 0.470,
                    "damage_rate": 0.610,
                },
            },
        }
        result = compile_offense(
            final_lineup(),
            hitter_profiles(),
            {},
            rising,
            fitted_priors(),
            live_config(),
        )

        self.assertLessEqual(
            abs(result.detail["cycle"]["traffic_adjustment"]), 0.035
        )
        self.assertLessEqual(
            abs(result.detail["cycle"]["damage_adjustment"]), 0.055
        )
        self.assertEqual(
            result.detail["cycle"]["method"], "single_ewma_residual"
        )
        self.assertFalse(
            result.detail["cycle"]["overall"]["traffic"][
                "three_day_model_eligible"
            ]
        )

    def test_response_summary_reports_weighted_views_and_actual_good_hitters(self):
        visual = visual_players(high_response=True)
        result = compile_offense(
            final_lineup(),
            hitter_profiles(),
            visual,
            batting_cycle(),
            fitted_priors(),
            live_config(),
        )

        summary = result.detail["response_summary"]
        self.assertGreater(
            summary["full_lineup"]["pitch_avg"],
            summary["top_six"]["pitch_avg"],
        )
        self.assertTrue(summary["good_hitters"])
        self.assertEqual(
            summary["good_hitters"],
            sorted(
                summary["good_hitters"],
                key=lambda row: row["adjusted_response"],
                reverse=True,
            ),
        )
        self.assertEqual(
            set(summary["good_hitters"][0]),
            {
                "player_id",
                "slot",
                "pitch_avg",
                "velocity_avg",
                "pitch_opportunities",
                "velocity_opportunities",
                "confidence",
                "adjusted_response",
            },
        )

    def test_result_does_not_retain_mutable_input_structures(self):
        lineup = final_lineup()
        profiles = hitter_profiles()
        visual = visual_players()
        cycle = batting_cycle()
        original = copy.deepcopy((lineup, profiles, visual, cycle))

        result = compile_offense(
            lineup, profiles, visual, cycle, fitted_priors(), live_config()
        )
        result.detail["coverage"]["hitter_profiles"] = 0

        self.assertEqual((lineup, profiles, visual, cycle), original)
        rebuilt = compile_offense(
            lineup, profiles, visual, cycle, fitted_priors(), live_config()
        )
        self.assertEqual(rebuilt.detail["coverage"]["hitter_profiles"], 9)

    def test_rejects_duplicate_lineup_players_with_domain_error(self):
        lineup = final_lineup()
        lineup["players"][1]["player_id"] = lineup["players"][0]["player_id"]

        with self.assertRaisesRegex(LiveInputError, "unique players"):
            compile_offense(
                lineup,
                hitter_profiles(),
                {},
                batting_cycle(),
                fitted_priors(),
                live_config(),
            )


if __name__ == "__main__":
    unittest.main()
