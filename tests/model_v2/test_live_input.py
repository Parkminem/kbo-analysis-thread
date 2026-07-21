import copy
from collections.abc import Mapping
import math
import unittest

from analysis_tools.model_v2.live_input import LiveInputError, compile_offense
from analysis_tools.model_v2.features import build_recency_features
from tests.model_v2.live_test_support import (
    batting_cycle,
    final_lineup,
    fitted_priors,
    hitter_profiles,
    live_config,
    visual_players,
)


class _HostileGetMapping(Mapping):
    def __init__(self, values):
        self._values = values

    def __getitem__(self, key):
        return self._values[key]

    def __iter__(self):
        return iter(self._values)

    def __len__(self):
        return len(self._values)

    def get(self, *_args, **_kwargs):
        raise RuntimeError("hostile get")


class _BrokenMapping(Mapping):
    def __getitem__(self, key):
        raise RuntimeError(f"broken item: {key}")

    def __iter__(self):
        raise RuntimeError("broken iteration")

    def __len__(self):
        return 1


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

    def test_cumulative_cycle_windows_use_each_plate_appearance_once(self):
        cycle = {
            "overall": {
                "season": {
                    "plate_appearances": 400,
                    "traffic_rate": 0.300,
                    "damage_rate": 0.400,
                },
                "30_day": {
                    "plate_appearances": 120,
                    "traffic_rate": 0.360,
                    "damage_rate": 0.460,
                },
                "14_day": {
                    "plate_appearances": 60,
                    "traffic_rate": 0.400,
                    "damage_rate": 0.500,
                },
                "7_day": {
                    "plate_appearances": 30,
                    "traffic_rate": 0.440,
                    "damage_rate": 0.540,
                },
                "3_day": {
                    "plate_appearances": 12,
                    "traffic_rate": 0.500,
                    "damage_rate": 0.620,
                },
            }
        }

        result = compile_offense(
            final_lineup(),
            hitter_profiles(),
            {},
            cycle,
            fitted_priors(),
            live_config(),
        )

        expected = build_recency_features(
            season={"rate": 0.300, "opportunities": 400},
            windows={
                "30day": {"rate": 0.320, "opportunities": 60},
                "14day": {"rate": 0.360, "opportunities": 30},
                "7day": {"rate": 0.440, "opportunities": 30},
                "3day": {"rate": 0.500, "opportunities": 12},
            },
            half_life_days=14.0,
            minimum_opportunities=20,
        )
        expected_damage = build_recency_features(
            season={"rate": 0.400, "opportunities": 400},
            windows={
                "30day": {"rate": 0.420, "opportunities": 60},
                "14day": {"rate": 0.460, "opportunities": 30},
                "7day": {"rate": 0.540, "opportunities": 30},
                "3day": {"rate": 0.620, "opportunities": 12},
            },
            half_life_days=14.0,
            minimum_opportunities=20,
        )
        traffic = result.detail["cycle"]["overall"]["traffic"]
        damage = result.detail["cycle"]["overall"]["damage"]
        self.assertEqual(traffic["opportunities"], 120)
        self.assertEqual(damage["opportunities"], 120)
        self.assertAlmostEqual(
            traffic["ewma_residual"], expected["ewma_residual"]
        )
        self.assertAlmostEqual(
            damage["ewma_residual"], expected_damage["ewma_residual"]
        )
        self.assertEqual(
            traffic["three_day_descriptive"]["opportunities"], 12
        )
        self.assertFalse(traffic["three_day_model_eligible"])

    def test_compact_cycle_aliases_are_deoverlapped_once(self):
        cycle = {
            "overall": {
                "season": {
                    "plate_appearances": 400,
                    "traffic_rate": 0.300,
                    "damage_rate": 0.400,
                },
                "30d": {
                    "plate_appearances": 120,
                    "traffic_rate": 0.360,
                    "damage_rate": 0.460,
                },
                "14d": {
                    "plate_appearances": 60,
                    "traffic_rate": 0.400,
                    "damage_rate": 0.500,
                },
                "7d": {
                    "plate_appearances": 30,
                    "traffic_rate": 0.440,
                    "damage_rate": 0.540,
                },
            }
        }

        result = compile_offense(
            final_lineup(),
            hitter_profiles(),
            {},
            cycle,
            fitted_priors(),
            live_config(),
        )

        overall = result.detail["cycle"]["overall"]
        self.assertEqual(overall["traffic"]["opportunities"], 120)
        self.assertEqual(overall["damage"]["opportunities"], 120)

    def test_duplicate_cycle_aliases_are_rejected(self):
        duplicate_rows = (
            (
                {
                    "plate_appearances": 60,
                    "traffic_rate": 0.400,
                    "damage_rate": 0.500,
                },
                {
                    "plate_appearances": 60,
                    "traffic_rate": 0.400,
                    "damage_rate": 0.500,
                },
            ),
            (
                {"plate_appearances": 60, "traffic_rate": 0.400},
                {"plate_appearances": 60, "damage_rate": 0.500},
            ),
        )
        for first, second in duplicate_rows:
            with self.subTest(first=first, second=second):
                cycle = {
                    "overall": {
                        "season": {
                            "plate_appearances": 400,
                            "traffic_rate": 0.300,
                            "damage_rate": 0.400,
                        },
                        "14d": first,
                        "14_day": second,
                    }
                }

                with self.assertRaisesRegex(
                    LiveInputError, "window labels must be unique"
                ):
                    compile_offense(
                        final_lineup(),
                        hitter_profiles(),
                        {},
                        cycle,
                        fitted_priors(),
                        live_config(),
                    )

    def test_identical_cumulative_windows_do_not_create_zero_division(self):
        cycle = {
            "overall": {
                "season": {
                    "plate_appearances": 300,
                    "traffic_rate": 0.300,
                    "damage_rate": 0.400,
                },
                "30_day": {
                    "plate_appearances": 60,
                    "traffic_rate": 0.400,
                    "damage_rate": 0.500,
                },
                "14_day": {
                    "plate_appearances": 60,
                    "traffic_rate": 0.400,
                    "damage_rate": 0.500,
                },
                "7_day": {
                    "plate_appearances": 30,
                    "traffic_rate": 0.440,
                    "damage_rate": 0.540,
                },
            }
        }

        result = compile_offense(
            final_lineup(),
            hitter_profiles(),
            {},
            cycle,
            fitted_priors(),
            live_config(),
        )

        traffic = result.detail["cycle"]["overall"]["traffic"]
        self.assertEqual(traffic["opportunities"], 60)
        self.assertTrue(math.isfinite(traffic["ewma_residual"]))

    def test_incoherent_cumulative_cycle_ledgers_are_rejected(self):
        cases = (
            ((60, 0.400), (61, 0.400)),
            ((120, 0.200), (60, 0.600)),
        )
        for wider, narrower in cases:
            with self.subTest(wider=wider, narrower=narrower):
                cycle = {
                    "overall": {
                        "season": {
                            "plate_appearances": 300,
                            "traffic_rate": 0.300,
                            "damage_rate": 0.400,
                        },
                        "30_day": {
                            "plate_appearances": wider[0],
                            "traffic_rate": wider[1],
                            "damage_rate": 0.500,
                        },
                        "14_day": {
                            "plate_appearances": narrower[0],
                            "traffic_rate": narrower[1],
                            "damage_rate": 0.500,
                        },
                    }
                }
                with self.assertRaisesRegex(LiveInputError, "cumulative cycle"):
                    compile_offense(
                        final_lineup(),
                        hitter_profiles(),
                        {},
                        cycle,
                        fitted_priors(),
                        live_config(),
                    )

    def test_cycle_window_weighted_numerator_cannot_exceed_season(self):
        cycle = {
            "overall": {
                "season": {
                    "plate_appearances": 400,
                    "traffic_rate": 0.100,
                    "damage_rate": 0.400,
                },
                "30_day": {
                    "plate_appearances": 120,
                    "traffic_rate": 0.900,
                    "damage_rate": 0.500,
                },
            }
        }

        with self.assertRaisesRegex(LiveInputError, "weighted numerators"):
            compile_offense(
                final_lineup(),
                hitter_profiles(),
                {},
                cycle,
                fitted_priors(),
                live_config(),
            )

    def test_split_cycle_weighted_numerator_cannot_exceed_season(self):
        valid_scope = {
            "season": {
                "plate_appearances": 400,
                "traffic_rate": 0.300,
                "damage_rate": 0.400,
            },
            "30_day": {
                "plate_appearances": 120,
                "traffic_rate": 0.400,
                "damage_rate": 0.500,
            },
        }
        split_scope = copy.deepcopy(valid_scope)
        split_scope["season"]["damage_rate"] = 0.100
        split_scope["30_day"]["damage_rate"] = 0.900

        with self.assertRaisesRegex(LiveInputError, "weighted numerators"):
            compile_offense(
                final_lineup(),
                hitter_profiles(),
                {},
                {"overall": valid_scope, "opposing_hand": split_scope},
                fitted_priors(),
                live_config(),
            )

    def test_high_recent_cycle_rates_pass_within_season_numerators(self):
        scope = {
            "season": {
                "plate_appearances": 400,
                "traffic_rate": 0.300,
                "damage_rate": 0.300,
            },
            "30_day": {
                "plate_appearances": 120,
                "traffic_rate": 0.900,
                "damage_rate": 0.900,
            },
        }

        result = compile_offense(
            final_lineup(),
            hitter_profiles(),
            {},
            {"overall": scope, "opposing_hand": copy.deepcopy(scope)},
            fitted_priors(),
            live_config(),
        )

        cycle = result.detail["cycle"]
        for scope_name in ("overall", "opposing_hand"):
            for metric in ("traffic", "damage"):
                self.assertEqual(cycle[scope_name][metric]["opportunities"], 120)
                self.assertGreater(cycle[scope_name][metric]["ewma_residual"], 0)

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

    def test_zero_opportunity_visual_avgs_are_unobserved_in_response_views(self):
        neutral = compile_offense(
            final_lineup(),
            hitter_profiles(),
            {},
            batting_cycle(),
            fitted_priors(),
            live_config(),
        )
        for unobserved_avg in (0.990, None):
            with self.subTest(unobserved_avg=unobserved_avg):
                visual = {
                    "players": [
                        {
                            "player_id": "AWAY-H1",
                            "pitch_avg": unobserved_avg,
                            "pitch_response_sample_sum": 0,
                            "velocity_avg": unobserved_avg,
                            "velocity_response_sample_sum": 0,
                        }
                    ]
                }
                result = compile_offense(
                    final_lineup(),
                    hitter_profiles(),
                    visual,
                    batting_cycle(),
                    fitted_priors(),
                    live_config(),
                )

                summary = result.detail["response_summary"]
                prior = summary["team_response_prior"]
                self.assertAlmostEqual(summary["full_lineup"]["pitch_avg"], prior)
                self.assertAlmostEqual(
                    summary["full_lineup"]["velocity_avg"], prior
                )
                self.assertAlmostEqual(summary["top_six"]["pitch_avg"], prior)
                self.assertAlmostEqual(summary["top_six"]["velocity_avg"], prior)
                self.assertEqual(summary["good_hitters"], [])
                self.assertIn("partial_visual_players:0/9", result.quality_flags)
                self.assertEqual(result.simulation, neutral.simulation)

    def test_good_hitters_require_secured_pitch_and_velocity_evidence(self):
        visual = {
            "players": [
                {
                    "player_id": "AWAY-H1",
                    "pitch_avg": 0.990,
                    "pitch_response_sample_sum": 100,
                    "velocity_avg": None,
                    "velocity_response_sample_sum": 0,
                }
            ]
        }

        result = compile_offense(
            final_lineup(),
            hitter_profiles(),
            visual,
            batting_cycle(),
            fitted_priors(),
            live_config(),
        )

        self.assertEqual(result.detail["response_summary"]["good_hitters"], [])
        self.assertIn("partial_visual_players:0/9", result.quality_flags)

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

    def test_public_and_nested_hostile_get_mappings_are_materialized(self):
        lineup = final_lineup()
        lineup["players"][0] = _HostileGetMapping(lineup["players"][0])
        profiles = hitter_profiles()
        profiles["players"][0] = _HostileGetMapping(profiles["players"][0])
        visual = visual_players()
        visual["players"][0] = _HostileGetMapping(visual["players"][0])
        fitted = fitted_priors()
        priors = {
            family: _HostileGetMapping(dict(means))
            for family, means in fitted.label_means.items()
        }
        priors["response_prior_strength"] = fitted.response_prior_strength

        result = compile_offense(
            _HostileGetMapping(lineup),
            _HostileGetMapping(profiles),
            _HostileGetMapping(visual),
            _HostileGetMapping(batting_cycle()),
            _HostileGetMapping(priors),
            _HostileGetMapping(live_config()),
        )

        self.assertEqual(result.detail["coverage"]["hitter_profiles"], 9)

    def test_mapping_materialization_failures_use_live_input_error(self):
        with self.assertRaisesRegex(LiveInputError, "materialize"):
            compile_offense(
                _BrokenMapping(),
                hitter_profiles(),
                visual_players(),
                batting_cycle(),
                fitted_priors(),
                live_config(),
            )

        lineup = final_lineup()
        lineup["players"][0] = _BrokenMapping()
        with self.assertRaisesRegex(LiveInputError, "materialize"):
            compile_offense(
                lineup,
                hitter_profiles(),
                visual_players(),
                batting_cycle(),
                fitted_priors(),
                live_config(),
            )

    def test_huge_numeric_config_input_uses_live_input_error(self):
        config = live_config()
        config["cycle_prior_plate_appearances"] = 10**1000

        with self.assertRaises(LiveInputError):
            compile_offense(
                final_lineup(),
                hitter_profiles(),
                visual_players(),
                batting_cycle(),
                fitted_priors(),
                config,
            )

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
