import copy
import json
from pathlib import Path
import unittest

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
        )

        self.assertEqual(result["status"], "available")
        self.assertIn("full_game_handicap", result["products"])
        priorities = result["priorities"]
        self.assertFalse(
            {item["team_id"] for item in priorities if item["kind"] in {"side", "handicap"}}
            == {"LG", "DOO"}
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
