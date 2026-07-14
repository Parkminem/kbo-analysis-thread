import unittest
from copy import deepcopy
from pathlib import Path

import yaml
from pydantic import ValidationError

from analysis_tools.model_v2.config import ModelConfig, load_config


class ModelConfigTest(unittest.TestCase):
    def test_repository_config_matches_approved_contract(self):
        config = load_config(Path("config/model_v2.yaml"))

        self.assertEqual(config.schema_version, "2.0")
        self.assertEqual(config.audit.expected_candidates, 73)
        self.assertEqual(
            config.audit.component_weights,
            {
                "starter_survival": 25,
                "scoring_environment": 20,
                "side_margin": 15,
                "traffic_creation": 15,
                "run_conversion": 15,
                "bullpen_timing_effect": 10,
            },
        )
        self.assertEqual(config.audit.minimum_components, 4)
        self.assertEqual(config.audit.minimum_original_weight, 70)
        self.assertEqual(config.simulation.draws, 10_000)
        self.assertEqual(config.simulation.seed, 20_260_714)
        self.assertEqual(config.simulation.interval_low, 0.15)
        self.assertEqual(config.simulation.interval_high, 0.85)
        self.assertEqual(config.market.full_game_handicap, 1.5)
        self.assertEqual(config.training.audit_window.start.isoformat(), "2026-06-19")
        self.assertEqual(config.training.audit_window.end.isoformat(), "2026-07-09")
        self.assertEqual(
            config.training.initial_training.start.isoformat(), "2024-03-01"
        )
        self.assertEqual(
            config.training.initial_training.end.isoformat(), "2025-12-31"
        )
        self.assertEqual(
            config.training.initial_validation.start.isoformat(), "2026-03-01"
        )
        self.assertEqual(
            config.training.initial_validation.end.isoformat(), "2026-06-18"
        )
        self.assertEqual(config.training.ewma_half_life_days, 14)
        self.assertFalse(config.market.allow_odds_as_features)
        self.assertEqual(config.sample_prior.initial_response_strength, 40.0)
        self.assertEqual(config.promotion.shadow_block_size, 30)
        self.assertEqual(config.promotion.minimum_shadow_games, 100)
        self.assertEqual(config.promotion.minimum_completed_blocks, 3)
        self.assertEqual(
            config.promotion.aggregate_c_rate_improvement_percentage_points, 3.0
        )
        self.assertEqual(config.promotion.minimum_improved_first_three_blocks, 2)
        self.assertEqual(
            config.promotion.maximum_block_regression_percentage_points, 5.0
        )
        self.assertEqual(config.promotion.sensitivity.minimum_represented_games, 5)
        self.assertEqual(config.promotion.sensitivity.minimum_remaining_games, 60)
        self.assertEqual(
            config.promotion.sensitivity.c_rate_margin_percentage_points, 1.0
        )

    def test_rejects_unknown_nested_key(self):
        config_data = self.repository_config_data()
        config_data["promotion"]["unexpected"] = True

        with self.assertRaisesRegex(ValidationError, "Extra inputs are not permitted"):
            ModelConfig.model_validate(config_data)

    def test_rejects_component_weights_with_wrong_total(self):
        config_data = self.repository_config_data()
        config_data["audit"]["component_weights"]["starter_survival"] = 24

        with self.assertRaisesRegex(
            ValidationError, "audit component weights must total 100"
        ):
            ModelConfig.model_validate(config_data)

    def test_rejects_component_weights_with_wrong_key_at_valid_total(self):
        config_data = self.repository_config_data()
        weights = config_data["audit"]["component_weights"]
        weights["unapproved_component"] = weights.pop("starter_survival")

        with self.assertRaisesRegex(ValidationError, "audit component weight keys"):
            ModelConfig.model_validate(config_data)

    @staticmethod
    def repository_config_data():
        config_path = Path("config/model_v2.yaml")
        return deepcopy(yaml.safe_load(config_path.read_text(encoding="utf-8")))


if __name__ == "__main__":
    unittest.main()
