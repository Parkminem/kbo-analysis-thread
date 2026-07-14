import unittest
from pathlib import Path

from analysis_tools.model_v2.config import load_config


class ModelConfigTest(unittest.TestCase):
    def test_repository_config_matches_approved_contract(self):
        config = load_config(Path("config/model_v2.yaml"))

        self.assertEqual(config.audit.expected_candidates, 73)
        self.assertEqual(sum(config.audit.component_weights.values()), 100)
        self.assertEqual(config.simulation.draws, 10_000)
        self.assertEqual(config.market.full_game_handicap, 1.5)
        self.assertEqual(config.training.audit_window.start.isoformat(), "2026-06-19")
        self.assertEqual(
            config.training.initial_validation.end.isoformat(), "2026-06-18"
        )
        self.assertFalse(config.market.allow_odds_as_features)


if __name__ == "__main__":
    unittest.main()
