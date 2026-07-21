import copy
import math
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

    def test_id_only_rows_do_not_satisfy_hitter_profile_coverage(self):
        profiles = {
            "players": [
                {"player_id": f"AWAY-H{slot}", "slot": slot}
                for slot in range(1, 10)
            ]
        }

        with self.assertRaisesRegex(LiveInputError, "hitter profile coverage"):
            compile_offense(
                final_lineup(),
                profiles,
                visual_players(high_response=True),
                batting_cycle(),
                fitted_priors(),
                live_config(),
            )

    def test_two_incomplete_profiles_are_neutral_and_not_good_hitters(self):
        profiles = hitter_profiles()
        del profiles["players"][7]["obp"]
        del profiles["players"][8]["expected_pa"]

        result = compile_offense(
            final_lineup(),
            profiles,
            visual_players(high_response=True),
            batting_cycle(),
            fitted_priors(),
            live_config(),
        )

        self.assertIn("partial_hitter_profiles:7/9", result.quality_flags)
        good_ids = {
            row["player_id"]
            for row in result.detail["response_summary"]["good_hitters"]
        }
        self.assertNotIn("AWAY-H8", good_ids)
        self.assertNotIn("AWAY-H9", good_ids)

    def test_two_nonfinite_or_out_of_range_profiles_are_neutral(self):
        profiles = hitter_profiles()
        profiles["players"][7]["obp"] = math.nan
        profiles["players"][7]["slg"] = 1.1
        profiles["players"][8]["expected_pa"] = 10**1000
        profiles["players"][8]["obp"] = math.inf

        result = compile_offense(
            final_lineup(),
            profiles,
            {},
            batting_cycle(),
            fitted_priors(),
            live_config(),
        )

        self.assertIn("partial_hitter_profiles:7/9", result.quality_flags)
        self.assertTrue(
            all(math.isfinite(value) for value in result.simulation.values())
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

    def test_one_visual_player_is_weighted_with_neutral_missing_slots(self):
        profiles = hitter_profiles()
        visual = visual_players(count=1, high_response=True)

        result = compile_offense(
            final_lineup(),
            profiles,
            visual,
            batting_cycle(),
            fitted_priors(),
            live_config(),
        )

        prior = result.detail["response_summary"]["team_response_prior"]
        expected_pa = [row["expected_pa"] for row in profiles["players"]]
        pitch_avg = visual["players"][0]["pitch_responses"][0]["avg"]
        expected = (
            pitch_avg * expected_pa[0] + prior * sum(expected_pa[1:])
        ) / sum(expected_pa)
        self.assertAlmostEqual(
            result.detail["response_summary"]["full_lineup"]["pitch_avg"],
            expected,
        )
        self.assertIn("partial_visual_players:1/9", result.quality_flags)

    def test_top_six_response_view_neutralizes_only_slots_two_through_six(self):
        profiles = hitter_profiles()
        source = visual_players(high_response=True)
        visual = {"players": [source["players"][0], source["players"][6]]}

        result = compile_offense(
            final_lineup(),
            profiles,
            visual,
            batting_cycle(),
            fitted_priors(),
            live_config(),
        )

        prior = result.detail["response_summary"]["team_response_prior"]
        top_six = profiles["players"][:6]
        first_avg = source["players"][0]["pitch_responses"][0]["avg"]
        expected = (
            first_avg * top_six[0]["expected_pa"]
            + prior * sum(row["expected_pa"] for row in top_six[1:])
        ) / sum(row["expected_pa"] for row in top_six)
        self.assertAlmostEqual(
            result.detail["response_summary"]["top_six"]["pitch_avg"],
            expected,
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
