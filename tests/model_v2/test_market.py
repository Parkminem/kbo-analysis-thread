import copy
import json
from pathlib import Path
import unittest

from analysis_tools.model_v2 import market as market_module
from analysis_tools.model_v2.market import (
    MarketThresholdError,
    run_projection,
    translate_thresholds,
)
from analysis_tools.model_v2.simulation import simulate_game


ROOT = Path(__file__).parents[1]
SIMULATION_FIXTURE = ROOT / "fixtures" / "model_v2" / "simulation_input.json"
FITTED_FIXTURE = ROOT / "fixtures" / "model_v2" / "fitted_model.json"
THRESHOLD_FIXTURE = ROOT / "fixtures" / "model_v2" / "market_thresholds.json"


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


class MarketTranslationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pregame = read_json(SIMULATION_FIXTURE)
        cls.fitted = read_json(FITTED_FIXTURE)
        cls.thresholds = read_json(THRESHOLD_FIXTURE)
        cls.simulation = simulate_game(cls.pregame)

    def test_rejects_any_handicap_other_than_exact_one_and_a_half(self):
        with self.assertRaises(MarketThresholdError):
            translate_thresholds(
                self.simulation,
                {"full_game_handicap": {"team_id": "LG", "line": -2.5}},
            )

    def test_exact_handicap_is_supported_without_opposite_priority_conflict(self):
        result = translate_thresholds(
            self.simulation,
            {
                "full_game_handicap": {"team_id": "LG", "line": -1.5},
                "side": {"team_id": "LG"},
            },
            priority_policy={
                "calibration_status": "calibrated",
                "minimum_no_tie_probability": 0.51,
                "minimum_win_probability_gap": 0.01,
                "require_v1_v2_direction_agreement": True,
            },
            priority_context={"v1_v2_direction_agreement": True},
        )

        self.assertEqual(result["status"], "available")
        self.assertIn("full_game_handicap", result["products"])
        priorities = result["priorities"]
        self.assertFalse(
            {item["team_id"] for item in priorities if item["kind"] in {"side", "handicap"}}
            == {"LG", "DOO"}
        )

    def test_side_reports_raw_and_no_tie_probabilities_separately(self):
        result = translate_thresholds(
            self.simulation,
            {"side": {"team_id": "LG"}},
        )

        side = result["products"]["full_game_side"]
        raw = side["probabilities"]
        conditional = side["conditional_probabilities"]
        self.assertAlmostEqual(
            conditional["home"],
            raw["home"] / (raw["home"] + raw["away"]),
            places=6,
        )
        self.assertAlmostEqual(conditional["home"] + conditional["away"], 1.0)

    def test_pending_calibration_blocks_side_and_linked_handicap_priorities(self):
        result = translate_thresholds(
            self.simulation,
            {
                "full_game_handicap": {"team_id": "LG", "line": -1.5},
                "side": {"team_id": "LG"},
            },
            priority_policy={
                "calibration_status": "pending",
                "minimum_no_tie_probability": None,
                "minimum_win_probability_gap": None,
                "require_v1_v2_direction_agreement": True,
            },
        )

        self.assertEqual(result["priorities"], [])
        self.assertEqual(
            {block["reason"] for block in result["priority_blocks"]},
            {"side_priority_calibration_pending", "linked_side_priority_ineligible"},
        )

    def test_pending_calibration_blocks_handicap_priority_without_side_threshold(self):
        result = translate_thresholds(
            self.simulation,
            {"full_game_handicap": {"team_id": "LG", "line": -1.5}},
            priority_policy={
                "calibration_status": "pending",
                "minimum_no_tie_probability": None,
                "minimum_win_probability_gap": None,
                "require_v1_v2_direction_agreement": True,
            },
        )

        self.assertEqual(result["priorities"], [])
        self.assertEqual(
            [block["reason"] for block in result["priority_blocks"]],
            ["linked_side_priority_ineligible"],
        )

    def test_nested_margin_percentiles_keep_handicap_cover_probability_non_degenerate(self):
        result = translate_thresholds(
            self.simulation,
            {"full_game_handicap": {"team_id": "LG", "line": -1.5}},
        )

        cover_probability = result["products"]["full_game_handicap"]["probabilities"]["cover"]
        self.assertGreater(cover_probability, 0.0)
        self.assertLess(cover_probability, 1.0)

    def test_calibrated_side_policy_enforces_probability_and_gap(self):
        result = translate_thresholds(
            self.simulation,
            {"side": {"team_id": "LG"}},
            priority_policy={
                "calibration_status": "calibrated",
                "minimum_no_tie_probability": 0.99,
                "minimum_win_probability_gap": 0.99,
                "require_v1_v2_direction_agreement": False,
            },
        )

        self.assertEqual(result["priorities"], [])
        self.assertEqual(
            {block["reason"] for block in result["priority_blocks"]},
            {
                "side_no_tie_probability_below_calibrated_minimum",
                "side_win_probability_gap_below_calibrated_minimum",
            },
        )

    def test_v1_v2_direction_disagreement_blocks_side_priority(self):
        result = translate_thresholds(
            self.simulation,
            {"side": {"team_id": "LG"}},
            priority_policy={
                "calibration_status": "calibrated",
                "minimum_no_tie_probability": 0.51,
                "minimum_win_probability_gap": 0.01,
                "require_v1_v2_direction_agreement": True,
            },
            priority_context={"v1_v2_direction_agreement": False},
        )

        self.assertEqual(result["priorities"], [])
        self.assertEqual(
            [block["reason"] for block in result["priority_blocks"]],
            ["v1_v2_direction_disagreement"],
        )

    def test_contact_only_context_blocks_team_exposures_and_over_priorities(self):
        result = translate_thresholds(
            self.simulation,
            {
                "side": {"team_id": "LG"},
                "full_game_handicap": {"team_id": "LG", "line": -1.5},
                "full_game_total": 4.5,
                "first_five_total": 3.5,
            },
            priority_policy={
                "calibration_status": "calibrated",
                "minimum_no_tie_probability": 0.51,
                "minimum_win_probability_gap": 0.01,
                "require_v1_v2_direction_agreement": False,
            },
            priority_context={
                "run_conversion_gate": {
                    "home": {"supported": False},
                    "away": {"supported": False},
                }
            },
        )

        blocked = {
            (block.get("kind"), block.get("segment"), block["reason"])
            for block in result["priority_blocks"]
        }
        expected = {
            ("side", "full_game", "run_conversion_gate_failed"),
            ("handicap", "full_game", "run_conversion_gate_failed"),
            ("side", "first_five", "run_conversion_gate_failed"),
            ("total", "full_game", "run_conversion_gate_failed"),
            ("total", "first_five", "run_conversion_gate_failed"),
        }
        self.assertTrue(expected.issubset(blocked))

    def test_first_five_under_is_blocked_when_selected_side_has_four_run_collapse_path(self):
        result = translate_thresholds(
            self.simulation,
            {"first_five_total": 5.5},
            priority_context={
                "starter_collapse": {"home": 0.10, "away": 0.40}
            },
        )

        product = result["products"]["first_five_total"]
        self.assertGreater(
            product["probabilities"]["under"],
            product["probabilities"]["over"],
        )
        self.assertIn(
            {
                "kind": "total",
                "segment": "first_five",
                "reason": "first_five_side_under_collapse_conflict",
            },
            result["priority_blocks"],
        )

    def test_weak_full_game_under_is_blocked_when_either_bullpen_confidence_is_low(self):
        result = translate_thresholds(
            self.simulation,
            {"full_game_total": 6.5},
            priority_context={
                "priority_guardrails": {
                    "minimum_bullpen_confidence": 0.20,
                    "weak_under_edge_ceiling": 0.05,
                    "newcomer_max_outs": 45,
                    "newcomer_max_pitch_mix_opportunities": 200,
                    "starter_survival_minimum_edge": 0.08,
                    "starter_uncertainty_threshold": 0.35,
                    "full_game_bullpen_tail_advantage": 0.10,
                    "late_bullpen_tail_risk_threshold": 0.35,
                },
                "bullpen_confidence": {"home": 0.15, "away": 0.25},
            },
        )

        product = result["products"]["full_game_total"]
        self.assertGreater(product["probabilities"]["under"], 0.50)
        self.assertLessEqual(product["probabilities"]["under"] - 0.50, 0.05)
        self.assertIn(
            {
                "kind": "total",
                "segment": "full_game",
                "direction": "under",
                "line": 6.5,
                "reason": "weak_under_low_bullpen_confidence",
            },
            result["priority_blocks"],
        )

    def test_weak_under_gate_includes_exact_five_point_edge(self):
        products = {
            "full_game_total": {
                "line": 8.5,
                "probabilities": {"under": 0.55, "over": 0.45, "push": 0.0}
            }
        }
        policy = {
            "minimum_bullpen_confidence": 0.20,
            "weak_under_edge_ceiling": 0.05,
            "newcomer_max_outs": 45,
            "newcomer_max_pitch_mix_opportunities": 200,
            "starter_survival_minimum_edge": 0.08,
            "starter_uncertainty_threshold": 0.35,
            "full_game_bullpen_tail_advantage": 0.10,
            "late_bullpen_tail_risk_threshold": 0.35,
        }

        block = market_module._weak_under_bullpen_conflict(
            products,
            policy,
            {"home": 0.19, "away": 0.30},
        )

        self.assertEqual(block["direction"], "under")
        self.assertEqual(block["line"], 8.5)

    def test_priority_guardrail_context_parses_the_exact_approved_policy(self):
        policy = {
            "minimum_bullpen_confidence": 0.20,
            "weak_under_edge_ceiling": 0.05,
            "newcomer_max_outs": 45,
            "newcomer_max_pitch_mix_opportunities": 200,
            "starter_survival_minimum_edge": 0.08,
            "starter_uncertainty_threshold": 0.35,
            "full_game_bullpen_tail_advantage": 0.10,
            "late_bullpen_tail_risk_threshold": 0.35,
        }

        self.assertEqual(
            market_module._priority_guardrail_context(
                {"priority_guardrails": policy}
            ),
            policy,
        )

    def test_newcomer_sample_blocks_selected_side_and_under_priorities(self):
        result = translate_thresholds(
            self.simulation,
            {
                "side": {"team_id": "LG"},
                "full_game_handicap": {"team_id": "LG", "line": -1.5},
                "full_game_total": 8.5,
                "first_five_total": 5.5,
            },
            priority_context={
                "priority_guardrails": {
                    "minimum_bullpen_confidence": 0.20,
                    "weak_under_edge_ceiling": 0.05,
                    "newcomer_max_outs": 45,
                    "newcomer_max_pitch_mix_opportunities": 200,
                    "starter_survival_minimum_edge": 0.08,
                    "starter_uncertainty_threshold": 0.35,
                    "full_game_bullpen_tail_advantage": 0.10,
                    "late_bullpen_tail_risk_threshold": 0.35,
                },
                "starter_sample": {
                    "home": {"outs": 18, "pitch_mix_opportunities": 80},
                    "away": {"outs": 180, "pitch_mix_opportunities": 900},
                },
            },
        )

        newcomer_blocks = {
            (block["kind"], block.get("segment"), block["reason"])
            for block in result["priority_blocks"]
            if block["reason"] == "newcomer_starter_sample_gate"
        }
        self.assertEqual(
            newcomer_blocks,
            {
                ("side", "full_game", "newcomer_starter_sample_gate"),
                ("side", "first_five", "newcomer_starter_sample_gate"),
                ("total", "full_game", "newcomer_starter_sample_gate"),
                ("total", "first_five", "newcomer_starter_sample_gate"),
            },
        )

    def test_newcomer_handicap_gate_uses_displayed_selection_after_probability_flip(self):
        flipped_away = self.simulation.to_dict()
        flipped_away["draws"] = [
            {"full_home": 2, "full_away": 5, "first_home": 1, "first_away": 2}
            for _ in range(100)
        ]
        flipped_home = self.simulation.to_dict()
        flipped_home["draws"] = [
            {"full_home": 5, "full_away": 2, "first_home": 2, "first_away": 1}
            for _ in range(100)
        ]
        context = {
            "priority_guardrails": {
                "minimum_bullpen_confidence": 0.20,
                "weak_under_edge_ceiling": 0.05,
                "newcomer_max_outs": 45,
                "newcomer_max_pitch_mix_opportunities": 200,
                "starter_survival_minimum_edge": 0.08,
                "starter_uncertainty_threshold": 0.35,
                "full_game_bullpen_tail_advantage": 0.10,
                "late_bullpen_tail_risk_threshold": 0.35,
            },
            "starter_sample": {
                "home": {"outs": 18, "pitch_mix_opportunities": 80},
                "away": {"outs": 180, "pitch_mix_opportunities": 900},
            },
        }

        raw_home_loses = translate_thresholds(
            flipped_away,
            {"full_game_handicap": {"team_id": "LG", "line": -1.5}},
            priority_context=context,
        )
        raw_away_loses = translate_thresholds(
            flipped_home,
            {"full_game_handicap": {"team_id": "DOO", "line": -1.5}},
            priority_context=context,
        )

        self.assertNotIn(
            "newcomer_starter_sample_gate",
            {
                row["reason"]
                for row in raw_home_loses["priority_blocks"]
                if row["kind"] == "handicap"
            },
        )
        self.assertIn(
            {
                "kind": "handicap",
                "segment": "full_game",
                "team_id": "LG",
                "line": 1.5,
                "reason": "newcomer_starter_sample_gate",
            },
            raw_away_loses["priority_blocks"],
        )

    def test_newcomer_gate_blocks_simulated_full_game_side_without_market_side_product(self):
        result = translate_thresholds(
            self.simulation,
            {"full_game_total": 8.5},
            priority_context={
                "priority_guardrails": {
                    "minimum_bullpen_confidence": 0.20,
                    "weak_under_edge_ceiling": 0.05,
                    "newcomer_max_outs": 45,
                    "newcomer_max_pitch_mix_opportunities": 200,
                    "starter_survival_minimum_edge": 0.08,
                    "starter_uncertainty_threshold": 0.35,
                    "full_game_bullpen_tail_advantage": 0.10,
                    "late_bullpen_tail_risk_threshold": 0.35,
                },
                "starter_sample": {
                    "home": {"outs": 18, "pitch_mix_opportunities": 80},
                    "away": {"outs": 180, "pitch_mix_opportunities": 900},
                },
            },
        )

        self.assertNotIn("full_game_side", result["products"])
        self.assertIn(
            {
                "kind": "side",
                "segment": "full_game",
                "team_id": "LG",
                "reason": "newcomer_starter_sample_gate",
            },
            result["priority_blocks"],
        )

    def test_opposite_side_and_handicap_are_rejected(self):
        with self.assertRaises(MarketThresholdError):
            translate_thresholds(
                self.simulation,
                {
                    "side": {"team_id": "LG"},
                    "full_game_handicap": {"team_id": "DOO", "line": 1.5},
                },
            )

    def test_market_metadata_and_prices_do_not_change_baseball_projection(self):
        baseline = run_projection(self.pregame, self.fitted, self.thresholds)
        changed = copy.deepcopy(self.pregame)
        changed["baseball_input"]["market"]["odds"] = {"home": 2.40, "away": 1.50}
        changed["baseball_input"]["market"]["source_url"] = "https://changed.invalid/market"
        changed_result = run_projection(changed, self.fitted, self.thresholds)

        self.assertEqual(baseline.baseball_projection_bytes, changed_result.baseball_projection_bytes)
        self.assertEqual(baseline.baseball_input_hash, changed_result.baseball_input_hash)
        self.assertEqual(baseline.draw_hash, changed_result.draw_hash)

    def test_threshold_line_changes_only_market_product(self):
        baseline = run_projection(self.pregame, self.fitted, self.thresholds)
        changed_thresholds = copy.deepcopy(self.thresholds)
        changed_thresholds["thresholds"]["full_game_total"] = 9.5
        changed = run_projection(self.pregame, self.fitted, changed_thresholds)

        self.assertEqual(baseline.baseball_projection_bytes, changed.baseball_projection_bytes)
        self.assertEqual(baseline.win_probability, changed.win_probability)
        self.assertNotEqual(baseline.over_probability, changed.over_probability)

    def test_missing_thresholds_are_machine_readable_and_emit_no_priority(self):
        result = run_projection(self.pregame, self.fitted)

        self.assertEqual(result.market_evaluation["status"], "unavailable")
        self.assertEqual(result.market_evaluation["priorities"], [])
        self.assertIn("thresholds_unavailable", result.market_evaluation["data_quality"])
        self.assertNotIn("full_game_total", result.market_evaluation["products"])

    def test_partial_thresholds_never_synthesize_missing_products(self):
        result = run_projection(
            self.pregame,
            self.fitted,
            {"thresholds": {"full_game_total": 8.5}},
        )

        self.assertEqual(result.market_evaluation["status"], "partial")
        self.assertIn("full_game_total", result.market_evaluation["products"])
        self.assertNotIn("first_five_total", result.market_evaluation["products"])
        self.assertNotIn("full_game_handicap", result.market_evaluation["products"])
        self.assertEqual(result.market_evaluation["priorities"], [])


if __name__ == "__main__":
    unittest.main()
