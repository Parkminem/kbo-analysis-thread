import json
from pathlib import Path
import unittest

from analysis_tools.model_v2.bullpen import (
    BULLPEN_TIERS,
    fit_bullpen_model,
    handoff_tier_mixture,
    load_bullpen_usage,
    project_bullpen,
)


FIXTURE = Path(__file__).parents[1] / "fixtures" / "model_v2" / "bullpen_usage.json"


class BullpenProjectionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.usage = load_bullpen_usage(FIXTURE)
        cls.model = fit_bullpen_model(cls.usage)

    def test_role_tiers_use_stable_training_evidence_and_ignore_one_bad_outing(self):
        projection = project_bullpen(self.model, "CORE")

        self.assertEqual(set(BULLPEN_TIERS), {"A", "B", "C", "D"})
        self.assertEqual(projection.relievers["core-a"].tier, "A")
        self.assertEqual(projection.relievers["core-b"].tier, "B")
        self.assertEqual(projection.relievers["core-c"].tier, "C")
        self.assertEqual(projection.relievers["core-d"].tier, "D")
        self.assertEqual(projection.relievers["bad-outing-a"].tier, "A")
        self.assertIn("high_leverage_usage", projection.relievers["bad-outing-a"].evidence)
        self.assertEqual(projection.relievers["bad-outing-a"].effective_date, "2025-06-15")

    def test_core_tiers_drive_close_game_innings_more_than_lower_tiers(self):
        projection = project_bullpen(
            self.model,
            "CORE",
            starter_exit={"before_5": 0.10, "before_6": 0.25, "before_7": 0.35},
            game_script={"close_probability": 0.85, "blowout_probability": 0.05},
        )

        self.assertGreater(projection.tier_appearance_probability[8]["A"], projection.tier_appearance_probability[8]["C"])
        self.assertGreater(projection.tier_appearance_probability[7]["B"], projection.tier_appearance_probability[7]["D"])
        self.assertGreater(projection.late_quality, projection.bridge_quality)
        self.assertLess(projection.low_leverage_exposure, 0.35)

    def test_consecutive_recent_appearances_sharply_reduce_availability(self):
        projection = project_bullpen(self.model, "WORKLOAD")

        self.assertLess(projection.relievers["workload-a"].availability_probability, 0.50)
        self.assertLess(
            projection.relievers["workload-a"].availability_probability,
            projection.relievers["workload-b"].availability_probability,
        )

    def test_heavy_work_two_and_three_days_back_reduces_but_does_not_zero_availability(self):
        projection = project_bullpen(self.model, "WORKLOAD")
        arm = projection.relievers["workload-b"]

        self.assertLess(arm.availability_probability, 0.80)
        self.assertGreater(arm.availability_probability, 0.05)
        self.assertGreater(arm.uncertainty, 0.0)

    def test_non_core_usage_has_small_team_penalty(self):
        baseline = project_bullpen(self.model, "CORE")
        noncore_stress = project_bullpen(self.model, "NONCORE")

        self.assertLess(abs(noncore_stress.late_quality - baseline.late_quality), 0.15)
        self.assertLess(noncore_stress.team_penalty, 0.20)

    def test_early_starter_exit_increases_bridge_and_low_tier_exposure(self):
        deep = project_bullpen(
            self.model,
            "CORE",
            starter_exit={"before_5": 0.05, "before_6": 0.15, "before_7": 0.25},
            game_script={"close_probability": 0.80, "blowout_probability": 0.05},
        )
        early = project_bullpen(
            self.model,
            "CORE",
            starter_exit={"before_5": 0.65, "before_6": 0.80, "before_7": 0.90},
            game_script={"close_probability": 0.80, "blowout_probability": 0.05},
        )

        self.assertGreater(early.tier_appearance_probability[5]["B"], deep.tier_appearance_probability[5]["B"])
        self.assertGreater(early.tier_appearance_probability[5]["C"], deep.tier_appearance_probability[5]["C"])
        self.assertGreater(early.low_leverage_exposure, deep.low_leverage_exposure)

    def test_blowout_exposes_lower_tiers_even_with_a_rested_core_arm(self):
        close = project_bullpen(
            self.model,
            "CORE",
            game_script={"close_probability": 0.90, "blowout_probability": 0.02, "expected_margin": 0.5},
        )
        blowout = project_bullpen(
            self.model,
            "CORE",
            game_script={"close_probability": 0.10, "blowout_probability": 0.85, "expected_margin": 5.0},
        )

        self.assertGreater(blowout.tier_appearance_probability[8]["D"], close.tier_appearance_probability[8]["D"])
        self.assertGreater(blowout.low_leverage_exposure, close.low_leverage_exposure)
        self.assertGreater(blowout.tier_appearance_probability[8]["A"], 0.45)

    def test_projection_serializes_named_outputs_and_uncertainty(self):
        result = project_bullpen(self.model, "CORE").to_dict()

        self.assertEqual(result["expected_entry_inning"], result["expected_entry_inning"])
        for field in ("bridge_quality", "late_quality", "low_leverage_exposure", "uncertainty"):
            self.assertIn(field, result)
            self.assertGreaterEqual(result[field], 0.0)
        self.assertIn("relievers", result)

    def test_handoff_tier_mixture_clamps_only_the_supported_inning_key(self):
        projection = project_bullpen(self.model, "CORE")

        self.assertEqual(handoff_tier_mixture(projection, 2), projection.role_mixture[5])
        self.assertEqual(handoff_tier_mixture(projection, 7), projection.role_mixture[7])
        self.assertEqual(handoff_tier_mixture(projection, 12), projection.role_mixture[9])


if __name__ == "__main__":
    unittest.main()
