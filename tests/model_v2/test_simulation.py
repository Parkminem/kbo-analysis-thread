import copy
import hashlib
import json
from pathlib import Path
import unittest
from unittest.mock import patch

import analysis_tools.model_v2.simulation as simulation_module
from analysis_tools.model_v2.simulation import (
    baseball_input_hash,
    simulate_game,
)


FIXTURE = Path(__file__).parents[1] / "fixtures" / "model_v2" / "simulation_input.json"


def fixture():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


class SimulationReproducibilityTest(unittest.TestCase):
    def test_same_snapshot_reproduces_ordered_draw_hash_and_summaries(self):
        payload = fixture()

        first = simulate_game(payload)
        second = simulate_game(copy.deepcopy(payload))

        self.assertEqual(first["draw_count"], 10000)
        self.assertEqual(first["draw_hash"], second["draw_hash"])
        self.assertEqual(first["baseball_input_hash"], second["baseball_input_hash"])
        self.assertEqual(first["score_summary"], second["score_summary"])
        self.assertEqual(first["winner_summary"], second["winner_summary"])
        self.assertEqual(first["percentiles"], second["percentiles"])

    def test_market_fields_do_not_change_baseball_hash_or_simulation(self):
        baseline = fixture()
        changed_market = copy.deepcopy(baseline)
        changed_market["baseball_input"]["market"]["odds"] = {"home": 4.99, "away": 1.11}
        changed_market["baseball_input"]["market"]["thresholds"] = {
            "first_five_total": 7.5,
            "full_game_total": 12.5,
        }

        first = simulate_game(baseline)
        second = simulate_game(changed_market)

        self.assertEqual(baseball_input_hash(baseline), baseball_input_hash(changed_market))
        self.assertEqual(first["draw_hash"], second["draw_hash"])
        self.assertEqual(first["score_summary"], second["score_summary"])


class SimulationSegmentOwnershipTest(unittest.TestCase):
    def test_late_tail_sigma_widens_only_full_game_upper_tail(self):
        baseline_payload = fixture()
        exposed_payload = copy.deepcopy(baseline_payload)
        for side in ("home", "away"):
            baseline_payload["baseball_input"]["bullpen"][side].update(
                {
                    "late_runs": 2.0,
                    "late_tail_risk": 1.0,
                    "late_tail_sigma": 0.0,
                }
            )
            exposed_payload["baseball_input"]["bullpen"][side].update(
                {
                    "late_runs": 2.0,
                    "late_tail_risk": 1.0,
                    "late_tail_sigma": 0.45,
                }
            )

        baseline = simulate_game(baseline_payload)
        exposed = simulate_game(exposed_payload)

        self.assertEqual(baseline["first_five"], exposed["first_five"])
        self.assertNotEqual(baseline["full_game"], exposed["full_game"])
        baseline_total = baseline["score_summary"]["full_game_total"]
        exposed_total = exposed["score_summary"]["full_game_total"]
        self.assertAlmostEqual(
            baseline_total["mean"],
            exposed_total["mean"],
            delta=0.20,
        )
        self.assertGreater(
            exposed_total["p90"] - exposed_total["p50"],
            baseline_total["p90"] - baseline_total["p50"],
        )

    def test_late_score_adds_tail_sigma_before_uncertainty_bound(self):
        offense = simulation_module._SideInputs(
            "HOME",
            {},
            {"damage_mean": 0.38, "traffic_mean": 0.33},
            {},
        )
        context = {
            "traffic_multiplier": 1.0,
            "damage_multiplier": 1.0,
            "uncertainty": 0.04,
        }

        def passed_sigma(bullpen):
            pitching = simulation_module._SideInputs("AWAY", {}, {}, bullpen)
            with patch.object(
                simulation_module,
                "_mean_preserving_lognormal",
                return_value=0.0,
            ) as transform:
                simulation_module._late_score(
                    offense,
                    pitching,
                    18.0,
                    context,
                    simulation_module._StableRandom("late-tail-sigma-capture"),
                )
            transform.assert_called_once()
            return transform.call_args.args[1]

        existing_raw_sigma = 0.12 + 1.5 * context["uncertainty"]
        missing_field_sigma = passed_sigma(
            {"late_runs": 1.0, "uncertainty": 0.12, "late_tail_risk": 1.0}
        )
        incremental_sigma = passed_sigma(
            {
                "late_runs": 1.0,
                "uncertainty": 0.12,
                "late_tail_risk": 1.0,
                "late_tail_sigma": 0.45,
            }
        )

        self.assertEqual(
            missing_field_sigma,
            simulation_module._bounded_uncertainty_sigma(existing_raw_sigma),
        )
        self.assertEqual(
            incremental_sigma,
            simulation_module._bounded_uncertainty_sigma(existing_raw_sigma + 0.45),
        )

    def test_late_bullpen_changes_full_game_but_not_first_five(self):
        baseline = fixture()
        changed_late = copy.deepcopy(baseline)
        changed_late["baseball_input"]["bullpen"]["home"]["late_runs"] = 2.80
        changed_late["baseball_input"]["bullpen"]["away"]["late_runs"] = 0.20

        first = simulate_game(baseline)
        second = simulate_game(changed_late)

        self.assertEqual(first["first_five"], second["first_five"])
        self.assertNotEqual(first["full_game"], second["full_game"])

    def test_starter_outs_change_both_segments(self):
        baseline = fixture()
        short_starters = copy.deepcopy(baseline)
        short_starters["baseball_input"]["home_starter"]["expected_outs"] = 9.0
        short_starters["baseball_input"]["away_starter"]["expected_outs"] = 9.0

        first = simulate_game(baseline)
        second = simulate_game(short_starters)

        self.assertNotEqual(first["first_five"], second["first_five"])
        self.assertNotEqual(first["full_game"], second["full_game"])

    def test_neutral_context_keeps_means_neutral_and_widens_uncertainty(self):
        baseline = fixture()
        neutral = copy.deepcopy(baseline)
        neutral["baseball_input"]["context"] = {
            "traffic_multiplier": 1.0,
            "damage_multiplier": 1.0,
            "uncertainty": 0.30,
        }

        first = simulate_game(baseline)
        second = simulate_game(neutral)

        self.assertAlmostEqual(
            first["score_summary"]["full_game_total"]["mean"],
            second["score_summary"]["full_game_total"]["mean"],
            delta=0.20,
        )
        self.assertGreater(
            second["score_summary"]["full_game_total"]["p90"]
            - second["score_summary"]["full_game_total"]["p10"],
            first["score_summary"]["full_game_total"]["p90"]
            - first["score_summary"]["full_game_total"]["p10"],
        )

    def test_starter_collapse_probability_preserves_first_five_upper_tail(self):
        stable = fixture()
        collapse_risk = copy.deepcopy(stable)
        stable["baseball_input"]["away_starter"]["collapse_probability"] = 0.0
        collapse_risk["baseball_input"]["away_starter"][
            "collapse_probability"
        ] = 0.45

        baseline = simulate_game(stable)
        exposed = simulate_game(collapse_risk)

        baseline_home = baseline["first_five"]["home"]
        exposed_home = exposed["first_five"]["home"]
        self.assertAlmostEqual(
            baseline_home["mean"],
            exposed_home["mean"],
            delta=0.20,
        )
        self.assertGreater(
            exposed_home["p90"] - exposed_home["p50"],
            baseline_home["p90"] - baseline_home["p50"],
        )

    def test_low_confidence_offense_is_direction_neutral_and_widens_range(self):
        trusted = fixture()
        low_confidence = copy.deepcopy(trusted)
        trusted["baseball_input"]["home_offense"]["uncertainty"] = 0.0
        low_confidence["baseball_input"]["home_offense"]["uncertainty"] = 0.55

        baseline = simulate_game(trusted)
        uncertain = simulate_game(low_confidence)

        baseline_home = baseline["first_five"]["home"]
        uncertain_home = uncertain["first_five"]["home"]
        self.assertAlmostEqual(
            baseline_home["mean"],
            uncertain_home["mean"],
            delta=0.20,
        )
        self.assertGreater(
            uncertain_home["stddev"],
            baseline_home["stddev"] + 0.15,
        )

    def test_extreme_low_confidence_cannot_destabilize_expected_runs(self):
        trusted = fixture()
        low_confidence = copy.deepcopy(trusted)
        low_confidence["baseball_input"]["away_starter"]["uncertainty"] = 3.0
        low_confidence["baseball_input"]["home_offense"]["uncertainty"] = 0.95
        low_confidence["baseball_input"]["context"]["uncertainty"] = 0.95

        baseline = simulate_game(trusted)
        uncertain = simulate_game(low_confidence)

        self.assertAlmostEqual(
            baseline["first_five"]["home"]["mean"],
            uncertain["first_five"]["home"]["mean"],
            delta=0.30,
        )
        self.assertLess(uncertain["first_five"]["home"]["stddev"], 4.0)


class SimulationAuditOutputTest(unittest.TestCase):
    def test_persists_ordered_percentiles_winner_margin_sources_and_entry_bands(self):
        result = simulate_game(fixture())

        self.assertEqual(result["percentiles"], (10, 25, 50, 75, 90))
        for summary in result["score_summary"].values():
            self.assertEqual(
                [summary[f"p{percentile}"] for percentile in result["percentiles"]],
                sorted(summary[f"p{percentile}"] for percentile in result["percentiles"]),
            )
        self.assertIn(result["winner_summary"]["most_likely"], {"LG", "DOO", "tie"})
        self.assertIn(result["margin_summary"]["class"], {"close", "separation"})
        self.assertEqual(result["starter_sources"]["home"]["source"], "confirmed_lineup")
        self.assertIn(result["bullpen_entry_bands"]["home"]["most_likely"], {"early", "normal", "late", "none"})
        self.assertEqual(len(result["draw_hash"]), 64)
        self.assertEqual(
            result["score_summary"]["full_game_total"]["mean"],
            result["score_summary"]["home"]["mean"] + result["score_summary"]["away"]["mean"],
        )


if __name__ == "__main__":
    unittest.main()
