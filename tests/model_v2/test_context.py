import copy
import json
from datetime import datetime
from pathlib import Path
import unittest

from pydantic import ValidationError

from analysis_tools.model_v2.context import (
    GameContextInput,
    project_game_context,
)


FIXTURE = Path(__file__).parents[1] / "fixtures" / "model_v2" / "game_contexts.json"
KST = datetime.fromisoformat("2026-07-17T18:30:00+09:00")


def fixture():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def context_from(name):
    data = fixture()
    payload = copy.deepcopy(data[name])
    payload["first_pitch"] = data["first_pitch"]
    return GameContextInput.model_validate(payload)


class GameContextOwnershipTest(unittest.TestCase):
    def test_missing_park_and_weather_use_neutral_modifiers_with_uncertainty(self):
        result = project_game_context(context_from("missing"))

        self.assertEqual(result.traffic_multiplier, 1.0)
        self.assertEqual(result.xbh_multiplier, 1.0)
        self.assertEqual(result.hr_multiplier, 1.0)
        self.assertEqual(result.runner_conversion_modifier, 0.0)
        self.assertIn("missing_context", result.uncertainty_flags)
        self.assertGreater(result.uncertainty, 0.0)

    def test_closed_roof_ignores_wind_and_precipitation(self):
        result = project_game_context(context_from("closed_roof"))
        altered_payload = context_from("closed_roof").model_dump(mode="python")
        altered_payload["weather"]["wind_speed_kph"] = 0.0
        altered_payload["weather"]["wind_direction_degrees"] = 270.0
        altered_payload["weather"]["precipitation_mm"] = 0.0
        altered = GameContextInput.model_validate(altered_payload)
        altered_result = project_game_context(altered)

        self.assertEqual(result.xbh_multiplier, altered_result.xbh_multiplier)
        self.assertEqual(result.hr_multiplier, altered_result.hr_multiplier)
        self.assertEqual(result.runner_conversion_modifier, 0.0)
        self.assertEqual(result.uncertainty, altered_result.uncertainty)

    def test_closed_roof_with_park_factor_does_not_require_weather(self):
        payload = fixture()["closed_roof"]
        payload.pop("weather")
        payload["first_pitch"] = fixture()["first_pitch"]
        payload["park_factor"] = {
            "version": "gocheok-2024-2025-v1",
            "effective_at": "2026-01-01T00:00:00+09:00",
            "traffic_multiplier": 0.98,
            "xbh_multiplier": 0.96,
            "hr_multiplier": 0.94,
        }
        context = GameContextInput.model_validate(payload)

        result = project_game_context(context)

        self.assertNotIn("missing_context", result.uncertainty_flags)
        self.assertIn("missing_defense", result.uncertainty_flags)
        self.assertIn("missing_catcher", result.uncertainty_flags)
        self.assertAlmostEqual(result.uncertainty, 0.14)

    def test_context_timestamps_at_or_after_first_pitch_are_rejected(self):
        payload = fixture()["open_weather"]
        payload["first_pitch"] = fixture()["first_pitch"]
        payload["source_timestamps"]["weather"] = fixture()["first_pitch"]

        with self.assertRaises(ValidationError):
            GameContextInput.model_validate(payload)

    def test_park_factor_effective_at_first_pitch_is_rejected(self):
        payload = fixture()["open_weather"]
        payload["first_pitch"] = fixture()["first_pitch"]
        payload["park_factor"]["effective_at"] = fixture()["first_pitch"]

        with self.assertRaises(ValidationError):
            GameContextInput.model_validate(payload)

    def test_defense_and_catcher_change_conversion_without_changing_traffic(self):
        baseline = context_from("missing")
        strong = context_from("open_weather")
        baseline_result = project_game_context(baseline)
        strong_result = project_game_context(strong)

        self.assertEqual(baseline_result.traffic_multiplier, strong_result.traffic_multiplier)
        self.assertEqual(strong_result.pitch_response_multiplier, 1.0)
        self.assertNotEqual(
            baseline_result.runner_conversion_modifier,
            strong_result.runner_conversion_modifier,
        )

    def test_context_only_effects_are_capped_below_strong_pick_threshold(self):
        result = project_game_context(context_from("open_weather"), base_confidence=0.99)

        self.assertLessEqual(result.confidence, result.strong_pick_cap)
        self.assertLessEqual(result.confidence, 0.85)

    def test_weather_changes_xbh_and_hr_but_not_traffic_or_pitch_response(self):
        baseline = context_from("missing")
        windy = context_from("open_weather")
        base_result = project_game_context(baseline)
        windy_result = project_game_context(windy)

        self.assertEqual(base_result.traffic_multiplier, windy_result.traffic_multiplier)
        self.assertEqual(
            base_result.pitch_response_multiplier,
            windy_result.pitch_response_multiplier,
        )
        self.assertGreater(windy_result.xbh_multiplier, base_result.xbh_multiplier)
        self.assertGreater(windy_result.hr_multiplier, base_result.hr_multiplier)

    def test_projection_retains_versioned_daily_park_factor(self):
        result = project_game_context(context_from("open_weather"))

        self.assertEqual(result.park_factor_version, "daily-2026-07-17")
        self.assertEqual(result["traffic_multiplier"], result.traffic_multiplier)
        self.assertEqual(result.to_dict()["roof_state"], "open")


if __name__ == "__main__":
    unittest.main()
