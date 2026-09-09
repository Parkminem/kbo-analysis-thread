import math
import tempfile
import unittest
import warnings
from copy import deepcopy
from datetime import date
from json import loads
from pathlib import Path
from unittest.mock import patch

import yaml
from pydantic import ValidationError

import analysis_tools.model_v2.config as config_module
from analysis_tools.model_v2.config import (
    ModelConfig,
    load_config,
    load_config_bytes,
)


class ModelConfigTest(unittest.TestCase):
    def test_bytes_loader_validates_the_supplied_snapshot(self):
        path = Path("config/model_v2.yaml")
        self.assertEqual(
            load_config_bytes(path.read_bytes(), source=str(path)),
            load_config(path),
        )

    def test_repository_config_matches_approved_contract(self):
        config = load_config(Path("config/model_v2.yaml"))

        self.assertEqual(config.schema_version, "2.0")
        self.assertEqual(config.audit.expected_candidates, 73)
        self.assertEqual(
            config.audit.component_weights.model_dump(),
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
        self.assertEqual(
            config.audit.external_variance_thresholds.model_dump(),
            {
                "game_errors": 2,
                "reliever_runs": 3,
                "reliever_inherited_runners": 2,
            },
        )
        self.assertEqual(config.simulation.draws, 10_000)
        self.assertEqual(config.simulation.seed, 20_260_714)
        self.assertEqual(config.simulation.interval_low, 0.15)
        self.assertEqual(config.simulation.interval_high, 0.85)
        self.assertEqual(config.market.full_game_handicap, 1.5)
        self.assertFalse(config.market.allow_odds_as_features)
        self.assertEqual(
            config.market.side_priority.model_dump(),
            {
                "calibration_status": "pending",
                "minimum_no_tie_probability": None,
                "minimum_win_probability_gap": None,
                "require_v1_v2_direction_agreement": True,
            },
        )
        self.assertEqual(
            config.market.priority_guardrails.model_dump(),
            {
                "minimum_bullpen_confidence": 0.20,
                "weak_under_edge_ceiling": 0.05,
                "newcomer_max_outs": 45,
                "newcomer_max_pitch_mix_opportunities": 200,
                "starter_survival_minimum_edge": 0.08,
                "starter_uncertainty_threshold": 0.35,
                "full_game_bullpen_tail_advantage": 0.10,
                "late_bullpen_tail_risk_threshold": 0.35,
            },
        )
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
        self.assertEqual(config.sample_prior.initial_response_strength, 40.0)
        self.assertEqual(config.live.minimum_hitter_profiles, 7)
        self.assertEqual(config.live.cycle_minimum_plate_appearances, 20)
        self.assertEqual(config.live.cycle_prior_plate_appearances, 120.0)
        self.assertEqual(config.live.cycle_max_traffic_adjustment, 0.035)
        self.assertEqual(config.live.cycle_max_damage_adjustment, 0.055)
        self.assertEqual(config.live.bullpen_bridge_innings, 1.0)
        self.assertEqual(config.live.bullpen_late_innings, 1.8)
        self.assertEqual(config.live.bullpen_quality_run_weight, 0.35)
        self.assertEqual(config.live.context_base_confidence, 0.92)
        self.assertEqual(config.live.bullpen_late_tail_variance_weight, 0.45)
        self.assertEqual(
            config.live.first_five_calibration_artifact,
            "data/fitted/first-five-calibration-v1.json",
        )
        self.assertEqual(
            config.live.bullpen_handoff_residual_artifact,
            "data/fitted/bullpen-handoff-residual-v1.json",
        )
        self.assertEqual(
            config.live.run_conversion_support_artifact,
            "data/fitted/run-conversion-support-v1.json",
        )
        self.assertEqual(config.live.calibration_artifact_max_age_days, 365)
        self.assertEqual(config.live.handoff_residual_mean_min, -1.0)
        self.assertEqual(config.live.handoff_residual_mean_max, 1.0)
        self.assertEqual(config.live.handoff_residual_sigma_max, 2.0)
        self.assertEqual(config.live.handoff_upper_tail_probability_max, 0.5)
        self.assertEqual(config.live.handoff_cluster_increment_runs_max, 3.0)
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

    def test_complete_config_serializes_and_deep_copies(self):
        config = load_config(Path("config/model_v2.yaml"))

        with warnings.catch_warnings(record=True) as caught_warnings:
            warnings.simplefilter("always")
            dumped = config.model_dump()
            dumped_json = config.model_dump_json()
            copied = config.model_copy(deep=True)

        self.assertEqual(caught_warnings, [])
        self.assertEqual(
            loads(dumped_json)["audit"]["component_weights"],
            dumped["audit"]["component_weights"],
        )
        self.assertEqual(copied.model_dump(), dumped)

    def test_component_weights_are_immutable_after_validation(self):
        config = ModelConfig.model_validate(self.repository_config_data())

        with self.assertRaises(TypeError):
            config.audit.component_weights["starter_survival"] = 24

    def test_component_weights_offer_mapping_style_access(self):
        weights = load_config(Path("config/model_v2.yaml")).audit.component_weights

        self.assertEqual(weights["starter_survival"], 25)
        self.assertEqual(sum(weights.values()), 100)

    def test_component_weight_lookup_rejects_non_weight_names(self):
        weights = load_config(Path("config/model_v2.yaml")).audit.component_weights

        for name in ("values", "items", "model_dump", "unknown_weight"):
            with self.subTest(name=name):
                with self.assertRaises(KeyError):
                    weights[name]

    def test_rejects_missing_yaml_owned_fields(self):
        missing_paths = (
            ("schema version", ("schema_version",)),
            ("audit expected candidates", ("audit", "expected_candidates")),
            ("audit starter weight", ("audit", "component_weights", "starter_survival")),
            (
                "audit scoring weight",
                ("audit", "component_weights", "scoring_environment"),
            ),
            ("audit side weight", ("audit", "component_weights", "side_margin")),
            (
                "audit traffic weight",
                ("audit", "component_weights", "traffic_creation"),
            ),
            (
                "audit conversion weight",
                ("audit", "component_weights", "run_conversion"),
            ),
            (
                "audit bullpen weight",
                ("audit", "component_weights", "bullpen_timing_effect"),
            ),
            ("audit minimum components", ("audit", "minimum_components")),
            ("audit original weight", ("audit", "minimum_original_weight")),
            (
                "audit error variance threshold",
                ("audit", "external_variance_thresholds", "game_errors"),
            ),
            (
                "audit reliever-run variance threshold",
                ("audit", "external_variance_thresholds", "reliever_runs"),
            ),
            (
                "audit inherited-runner variance threshold",
                (
                    "audit",
                    "external_variance_thresholds",
                    "reliever_inherited_runners",
                ),
            ),
            ("simulation draws", ("simulation", "draws")),
            ("simulation seed", ("simulation", "seed")),
            ("simulation low interval", ("simulation", "interval_low")),
            ("simulation high interval", ("simulation", "interval_high")),
            ("market handicap", ("market", "full_game_handicap")),
            ("market odds isolation", ("market", "allow_odds_as_features")),
            (
                "side calibration status",
                ("market", "side_priority", "calibration_status"),
            ),
            (
                "side no-tie threshold",
                ("market", "side_priority", "minimum_no_tie_probability"),
            ),
            (
                "side probability gap",
                ("market", "side_priority", "minimum_win_probability_gap"),
            ),
            (
                "side direction agreement",
                (
                    "market",
                    "side_priority",
                    "require_v1_v2_direction_agreement",
                ),
            ),
            (
                "priority guardrail bullpen confidence",
                ("market", "priority_guardrails", "minimum_bullpen_confidence"),
            ),
            (
                "priority guardrail under edge",
                ("market", "priority_guardrails", "weak_under_edge_ceiling"),
            ),
            (
                "priority guardrail starter outs",
                ("market", "priority_guardrails", "newcomer_max_outs"),
            ),
            (
                "priority guardrail pitch sample",
                (
                    "market",
                    "priority_guardrails",
                    "newcomer_max_pitch_mix_opportunities",
                ),
            ),
            (
                "priority guardrail starter survival edge",
                (
                    "market",
                    "priority_guardrails",
                    "starter_survival_minimum_edge",
                ),
            ),
            (
                "priority guardrail starter uncertainty",
                (
                    "market",
                    "priority_guardrails",
                    "starter_uncertainty_threshold",
                ),
            ),
            (
                "priority guardrail bullpen tail advantage",
                (
                    "market",
                    "priority_guardrails",
                    "full_game_bullpen_tail_advantage",
                ),
            ),
            (
                "priority guardrail late bullpen tail risk",
                (
                    "market",
                    "priority_guardrails",
                    "late_bullpen_tail_risk_threshold",
                ),
            ),
            ("training audit start", ("training", "audit_window", "start")),
            ("training audit end", ("training", "audit_window", "end")),
            (
                "training initial start",
                ("training", "initial_training", "start"),
            ),
            ("training initial end", ("training", "initial_training", "end")),
            (
                "training validation start",
                ("training", "initial_validation", "start"),
            ),
            (
                "training validation end",
                ("training", "initial_validation", "end"),
            ),
            ("training half life", ("training", "ewma_half_life_days")),
            ("response prior", ("sample_prior", "initial_response_strength")),
            ("live config", ("live",)),
            ("live hitter profiles", ("live", "minimum_hitter_profiles")),
            (
                "live cycle minimum sample",
                ("live", "cycle_minimum_plate_appearances"),
            ),
            (
                "live cycle prior sample",
                ("live", "cycle_prior_plate_appearances"),
            ),
            (
                "live cycle traffic cap",
                ("live", "cycle_max_traffic_adjustment"),
            ),
            (
                "live cycle damage cap",
                ("live", "cycle_max_damage_adjustment"),
            ),
            (
                "live bullpen bridge innings",
                ("live", "bullpen_bridge_innings"),
            ),
            ("live bullpen late innings", ("live", "bullpen_late_innings")),
            (
                "live bullpen quality weight",
                ("live", "bullpen_quality_run_weight"),
            ),
            (
                "live context confidence",
                ("live", "context_base_confidence"),
            ),
            (
                "live first-five artifact",
                ("live", "first_five_calibration_artifact"),
            ),
            (
                "live handoff artifact",
                ("live", "bullpen_handoff_residual_artifact"),
            ),
            (
                "live conversion artifact",
                ("live", "run_conversion_support_artifact"),
            ),
            (
                "live artifact age",
                ("live", "calibration_artifact_max_age_days"),
            ),
            (
                "live handoff mean minimum",
                ("live", "handoff_residual_mean_min"),
            ),
            (
                "live handoff mean maximum",
                ("live", "handoff_residual_mean_max"),
            ),
            (
                "live handoff sigma maximum",
                ("live", "handoff_residual_sigma_max"),
            ),
            (
                "live handoff tail maximum",
                ("live", "handoff_upper_tail_probability_max"),
            ),
            (
                "live handoff cluster maximum",
                ("live", "handoff_cluster_increment_runs_max"),
            ),
            ("promotion block size", ("promotion", "shadow_block_size")),
            ("promotion games", ("promotion", "minimum_shadow_games")),
            ("promotion completed blocks", ("promotion", "minimum_completed_blocks")),
            (
                "promotion aggregate improvement",
                ("promotion", "aggregate_c_rate_improvement_percentage_points"),
            ),
            (
                "promotion required improvements",
                ("promotion", "minimum_improved_first_three_blocks"),
            ),
            (
                "promotion regression",
                ("promotion", "maximum_block_regression_percentage_points"),
            ),
            (
                "sensitivity represented games",
                ("promotion", "sensitivity", "minimum_represented_games"),
            ),
            (
                "sensitivity remaining games",
                ("promotion", "sensitivity", "minimum_remaining_games"),
            ),
            (
                "sensitivity margin",
                ("promotion", "sensitivity", "c_rate_margin_percentage_points"),
            ),
        )

        for name, path in missing_paths:
            with self.subTest(name=name):
                config_data = self.repository_config_data()
                self.remove_path(config_data, path)
                with self.assertRaises(ValidationError):
                    ModelConfig.model_validate(config_data)

    def test_rejects_unknown_nested_key(self):
        config_data = self.repository_config_data()
        config_data["promotion"]["unexpected"] = True

        with self.assertRaisesRegex(ValidationError, "Extra inputs are not permitted"):
            ModelConfig.model_validate(config_data)

    def test_rejects_invalid_component_weight_contracts(self):
        invalid_cases = (
            ("wrong total", self.change_component_weight_total),
            ("wrong key", self.replace_component_weight_key),
            ("non-integer", self.set_non_integer_component_weight),
            ("negative compensating weight", self.set_negative_compensating_weight),
            ("weight above one hundred", self.set_weight_above_one_hundred),
        )

        for name, change in invalid_cases:
            with self.subTest(name=name):
                config_data = self.repository_config_data()
                change(config_data)
                with self.assertRaises(ValidationError):
                    ModelConfig.model_validate(config_data)

    def test_external_variance_thresholds_are_nonnegative(self):
        for field in (
            "game_errors",
            "reliever_runs",
            "reliever_inherited_runners",
        ):
            with self.subTest(field=field):
                config_data = self.repository_config_data()
                config_data["audit"]["external_variance_thresholds"][field] = -1
                with self.assertRaises(ValidationError):
                    ModelConfig.model_validate(config_data)

    def test_rejects_string_values_instead_of_coercing_them(self):
        invalid_cases = (
            ("draws", "10000"),
            ("seed", "20260714"),
            ("allow_odds_as_features", "false"),
            ("component_weight", "25"),
        )

        for field, value in invalid_cases:
            with self.subTest(field=field):
                config_data = self.repository_config_data()
                if field == "component_weight":
                    config_data["audit"]["component_weights"]["starter_survival"] = value
                elif field == "allow_odds_as_features":
                    config_data["market"][field] = value
                else:
                    config_data["simulation"][field] = value
                with self.assertRaises(ValidationError):
                    ModelConfig.model_validate(config_data)

    def test_rejects_non_boolean_odds_feature_values(self):
        for value in (0, 0.0, 1, True):
            with self.subTest(value=value):
                config_data = self.repository_config_data()
                config_data["market"]["allow_odds_as_features"] = value
                with self.assertRaises(ValidationError):
                    ModelConfig.model_validate(config_data)

    def test_rejects_invalid_priority_guardrail_ranges(self):
        invalid_cases = (
            (
                "starter_survival_minimum_edge",
                -0.01,
                "greater_than_equal",
            ),
            ("starter_survival_minimum_edge", 1.01, "less_than_equal"),
            (
                "starter_uncertainty_threshold",
                -0.01,
                "greater_than_equal",
            ),
            ("starter_uncertainty_threshold", 4.01, "less_than_equal"),
            (
                "full_game_bullpen_tail_advantage",
                -0.01,
                "greater_than_equal",
            ),
            ("full_game_bullpen_tail_advantage", 1.01, "less_than_equal"),
            (
                "late_bullpen_tail_risk_threshold",
                -0.01,
                "greater_than_equal",
            ),
            ("late_bullpen_tail_risk_threshold", 1.01, "less_than_equal"),
        )

        for field, value, expected_error_type in invalid_cases:
            with self.subTest(field=field, value=value):
                config_data = self.repository_config_data()
                config_data["market"]["priority_guardrails"][field] = value
                with self.assertRaises(ValidationError) as raised:
                    ModelConfig.model_validate(config_data)
                self.assertTrue(
                    any(
                        error["loc"][-1] == field
                        and error["type"] == expected_error_type
                        for error in raised.exception.errors()
                    )
                )

    def test_rejects_invalid_live_configuration(self):
        invalid_cases = (
            ("too few hitter profiles", "minimum_hitter_profiles", 0),
            ("too many hitter profiles", "minimum_hitter_profiles", 10),
            (
                "non-integer hitter profiles",
                "minimum_hitter_profiles",
                7.0,
            ),
            (
                "non-positive cycle sample",
                "cycle_minimum_plate_appearances",
                0,
            ),
            (
                "non-integer cycle sample",
                "cycle_minimum_plate_appearances",
                20.0,
            ),
            ("non-positive cycle prior", "cycle_prior_plate_appearances", 0.0),
            ("negative traffic cap", "cycle_max_traffic_adjustment", -0.001),
            ("excess traffic cap", "cycle_max_traffic_adjustment", 0.201),
            ("negative damage cap", "cycle_max_damage_adjustment", -0.001),
            ("excess damage cap", "cycle_max_damage_adjustment", 0.201),
            ("non-positive bridge innings", "bullpen_bridge_innings", 0.0),
            ("excess bridge innings", "bullpen_bridge_innings", 3.1),
            ("non-positive late innings", "bullpen_late_innings", 0.0),
            ("excess late innings", "bullpen_late_innings", 5.1),
            ("negative bullpen weight", "bullpen_quality_run_weight", -0.1),
            ("excess bullpen weight", "bullpen_quality_run_weight", 1.1),
            ("negative context confidence", "context_base_confidence", -0.1),
            ("excess context confidence", "context_base_confidence", 1.1),
            ("string context confidence", "context_base_confidence", "0.92"),
            ("non-finite context confidence", "context_base_confidence", math.nan),
        )

        for name, field, value in invalid_cases:
            with self.subTest(name=name):
                config_data = self.repository_config_data()
                config_data["live"][field] = value
                with self.assertRaises(ValidationError):
                    ModelConfig.model_validate(config_data)

    def test_bullpen_late_tail_variance_weight_is_required(self):
        config_data = self.repository_config_data()
        config_data["live"].pop("bullpen_late_tail_variance_weight", None)

        with self.assertRaises(ValidationError):
            ModelConfig.model_validate(config_data)

    def test_rejects_out_of_range_bullpen_late_tail_variance_weight(self):
        invalid_cases = (
            (-0.01, "greater_than_equal"),
            (1.01, "less_than_equal"),
        )

        for value, expected_error_type in invalid_cases:
            with self.subTest(value=value):
                config_data = self.repository_config_data()
                config_data["live"]["bullpen_late_tail_variance_weight"] = value
                with self.assertRaises(ValidationError) as raised:
                    ModelConfig.model_validate(config_data)
                self.assertTrue(
                    any(
                        error["loc"][-1]
                        == "bullpen_late_tail_variance_weight"
                        and error["type"] == expected_error_type
                        for error in raised.exception.errors()
                    )
                )

    def test_rejects_invalid_calibration_live_configuration(self):
        invalid_cases = (
            ("first_five_calibration_artifact", ""),
            ("bullpen_handoff_residual_artifact", ""),
            ("run_conversion_support_artifact", ""),
            ("calibration_artifact_max_age_days", -1),
            ("calibration_artifact_max_age_days", 1.0),
            ("handoff_residual_mean_min", math.nan),
            ("handoff_residual_mean_max", math.inf),
            ("handoff_residual_sigma_max", -0.1),
            ("handoff_upper_tail_probability_max", 1.01),
            ("handoff_cluster_increment_runs_max", -0.1),
        )
        for field, value in invalid_cases:
            with self.subTest(field=field, value=value):
                config_data = self.repository_config_data()
                config_data["live"][field] = value
                with self.assertRaises(ValidationError):
                    ModelConfig.model_validate(config_data)

        config_data = self.repository_config_data()
        config_data["live"]["handoff_residual_mean_min"] = 0.2
        config_data["live"]["handoff_residual_mean_max"] = 0.1
        with self.assertRaisesRegex(ValidationError, "minimum"):
            ModelConfig.model_validate(config_data)

    def test_calibration_artifact_paths_are_normalized_versioned_repository_paths(self):
        filenames = {
            "first_five_calibration_artifact": "first-five-calibration-v1.json",
            "bullpen_handoff_residual_artifact": "bullpen-handoff-residual-v1.json",
            "run_conversion_support_artifact": "run-conversion-support-v1.json",
        }
        for field, filename in filenames.items():
            invalid = (
                f"/tmp/{filename}",
                f"data/fitted/../{filename}",
                f"./data/fitted/{filename}",
                f"data//fitted/{filename}",
                f"reports/{filename}",
                f"data/fitted/wrong-{filename}",
                f"data/fitted/{filename}\n",
                f"data\\fitted\\{filename}",
            )
            for value in invalid:
                with self.subTest(field=field, value=repr(value)):
                    config_data = self.repository_config_data()
                    config_data["live"][field] = value
                    with self.assertRaisesRegex(ValidationError, "artifact path"):
                        ModelConfig.model_validate(config_data)

    def test_calibration_artifact_path_rejects_resolvable_symlink_escape(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fitted = root / "data" / "fitted"
            fitted.mkdir(parents=True)
            outside = root / "outside"
            outside.mkdir()
            (fitted / "escape").symlink_to(outside, target_is_directory=True)
            config_data = self.repository_config_data()
            config_data["live"]["first_five_calibration_artifact"] = (
                "data/fitted/escape/first-five-calibration-v1.json"
            )

            with patch.object(config_module, "_REPOSITORY_ROOT", root), self.assertRaisesRegex(
                ValidationError, "artifact path"
            ):
                ModelConfig.model_validate(config_data)

    def test_calibration_artifact_path_rejects_every_symlink_component(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            real_data = root / "real-data"
            (real_data / "fitted").mkdir(parents=True)
            (root / "data").symlink_to(real_data, target_is_directory=True)
            config_data = self.repository_config_data()

            with patch.object(config_module, "_REPOSITORY_ROOT", root), self.assertRaisesRegex(
                ValidationError, "artifact path"
            ):
                ModelConfig.model_validate(config_data)

    def test_calibration_artifact_paths_reject_unicode_control_and_format_characters(self):
        filename = "first-five-calibration-v1.json"
        for character in ("\u0085", "\u009f", "\u202e"):
            with self.subTest(character=ascii(character)):
                config_data = self.repository_config_data()
                config_data["live"]["first_five_calibration_artifact"] = (
                    f"data/fitted/{character}{filename}"
                )
                with self.assertRaisesRegex(
                    ValidationError, "control or format"
                ):
                    ModelConfig.model_validate(config_data)

    def test_pending_side_calibration_rejects_unapproved_thresholds(self):
        config_data = self.repository_config_data()
        config_data["market"]["side_priority"]["minimum_no_tie_probability"] = 0.53

        with self.assertRaises(ValidationError):
            ModelConfig.model_validate(config_data)

    def test_calibrated_side_policy_requires_both_valid_thresholds(self):
        config_data = self.repository_config_data()
        policy = config_data["market"]["side_priority"]
        policy["calibration_status"] = "calibrated"
        policy["minimum_no_tie_probability"] = 0.55

        with self.assertRaises(ValidationError):
            ModelConfig.model_validate(config_data)

        policy["minimum_win_probability_gap"] = 0.05
        validated = ModelConfig.model_validate(config_data)
        self.assertEqual(validated.market.side_priority.calibration_status, "calibrated")

    def test_rejects_safety_invariant_violations(self):
        invalid_cases = (
            ("interval below zero", self.set_interval_low_below_zero),
            ("interval above one", self.set_interval_high_above_one),
            ("interval reversed", self.reverse_interval),
            ("handicap changed", self.change_handicap),
            ("odds enabled", self.enable_odds),
            ("date window reversed", self.reverse_audit_window),
            ("training and validation overlap", self.overlap_training_and_validation),
            ("window chronology", self.overlap_validation_and_audit),
            ("non-positive half life", self.zero_half_life),
            ("no expected candidates", self.zero_expected_candidates),
            ("too few audit components", self.zero_minimum_components),
            ("too many audit components", self.exceed_minimum_components),
            ("negative original audit weight", self.negative_original_weight),
            ("original audit weight above one hundred", self.exceed_original_weight),
            ("non-positive prior", self.zero_prior_strength),
            ("non-positive promotion block", self.zero_shadow_block_size),
            ("non-positive promotion games", self.zero_shadow_games),
            ("non-positive completed blocks", self.zero_completed_blocks),
            ("non-positive required improvements", self.zero_required_improvements),
            ("improved blocks exceed completed", self.exceed_completed_blocks),
            ("four improved first-three blocks", self.set_four_improved_blocks),
            ("fewer than three completed blocks", self.set_two_completed_blocks),
            ("non-positive sensitivity group", self.zero_represented_games),
            ("non-positive sensitivity remainder", self.zero_remaining_games),
            ("percentage above range", self.exceed_aggregate_percentage),
            ("percentage not finite", self.set_non_finite_regression),
            ("margin below range", self.set_negative_sensitivity_margin),
            ("invalid schema version", self.clear_schema_version),
            ("invalid schema format", self.set_invalid_schema_format),
            ("unsupported schema version", self.set_unsupported_schema_version),
        )

        for name, change in invalid_cases:
            with self.subTest(name=name):
                config_data = self.repository_config_data()
                change(config_data)
                with self.assertRaises(ValidationError):
                    ModelConfig.model_validate(config_data)

    def test_rejects_empty_or_malformed_yaml(self):
        for content in ("", "audit: ["):
            with self.subTest(content=content):
                with self.temporary_config(content) as path:
                    with self.assertRaisesRegex(ValueError, "configuration YAML"):
                        load_config(path)

    def test_rejects_duplicate_yaml_keys(self):
        content = 'schema_version: "2.0"\nschema_version: "2.1"\n'

        with self.temporary_config(content) as path:
            with self.assertRaisesRegex(ValueError, "duplicate key"):
                load_config(path)

    def test_rejects_unhashable_yaml_mapping_keys(self):
        content = "? [unhashable, key]\n: value\n"

        with self.temporary_config(content) as path:
            with self.assertRaisesRegex(ValueError, "invalid configuration YAML in"):
                load_config(path)

    @staticmethod
    def repository_config_data():
        config_path = Path("config/model_v2.yaml")
        return deepcopy(yaml.safe_load(config_path.read_text(encoding="utf-8")))

    @staticmethod
    def change_component_weight_total(config_data):
        config_data["audit"]["component_weights"]["starter_survival"] = 24

    @staticmethod
    def set_negative_compensating_weight(config_data):
        weights = config_data["audit"]["component_weights"]
        weights["starter_survival"] = -1
        weights["scoring_environment"] = 46

    @staticmethod
    def set_weight_above_one_hundred(config_data):
        weights = config_data["audit"]["component_weights"]
        weights["starter_survival"] = 101
        weights["scoring_environment"] = -56

    @staticmethod
    def replace_component_weight_key(config_data):
        weights = config_data["audit"]["component_weights"]
        weights["unapproved_component"] = weights.pop("starter_survival")

    @staticmethod
    def set_non_integer_component_weight(config_data):
        config_data["audit"]["component_weights"]["starter_survival"] = 25.0

    @staticmethod
    def set_interval_low_below_zero(config_data):
        config_data["simulation"]["interval_low"] = -0.1

    @staticmethod
    def set_interval_high_above_one(config_data):
        config_data["simulation"]["interval_high"] = 1.1

    @staticmethod
    def reverse_interval(config_data):
        config_data["simulation"]["interval_low"] = 0.85

    @staticmethod
    def change_handicap(config_data):
        config_data["market"]["full_game_handicap"] = 1.0

    @staticmethod
    def enable_odds(config_data):
        config_data["market"]["allow_odds_as_features"] = True

    @staticmethod
    def reverse_audit_window(config_data):
        config_data["training"]["audit_window"] = {
            "start": date(2026, 7, 9),
            "end": date(2026, 6, 19),
        }

    @staticmethod
    def overlap_validation_and_audit(config_data):
        config_data["training"]["audit_window"]["start"] = date(2026, 6, 18)

    @staticmethod
    def overlap_training_and_validation(config_data):
        config_data["training"]["initial_validation"]["start"] = date(2025, 12, 31)

    @staticmethod
    def zero_half_life(config_data):
        config_data["training"]["ewma_half_life_days"] = 0

    @staticmethod
    def zero_expected_candidates(config_data):
        config_data["audit"]["expected_candidates"] = 0

    @staticmethod
    def zero_minimum_components(config_data):
        config_data["audit"]["minimum_components"] = 0

    @staticmethod
    def exceed_minimum_components(config_data):
        config_data["audit"]["minimum_components"] = 7

    @staticmethod
    def negative_original_weight(config_data):
        config_data["audit"]["minimum_original_weight"] = -1

    @staticmethod
    def exceed_original_weight(config_data):
        config_data["audit"]["minimum_original_weight"] = 101

    @staticmethod
    def zero_prior_strength(config_data):
        config_data["sample_prior"]["initial_response_strength"] = 0.0

    @staticmethod
    def zero_shadow_block_size(config_data):
        config_data["promotion"]["shadow_block_size"] = 0

    @staticmethod
    def zero_shadow_games(config_data):
        config_data["promotion"]["minimum_shadow_games"] = 0

    @staticmethod
    def zero_completed_blocks(config_data):
        config_data["promotion"]["minimum_completed_blocks"] = 0

    @staticmethod
    def zero_required_improvements(config_data):
        config_data["promotion"]["minimum_improved_first_three_blocks"] = 0

    @staticmethod
    def exceed_completed_blocks(config_data):
        config_data["promotion"]["minimum_improved_first_three_blocks"] = 4

    @staticmethod
    def set_four_improved_blocks(config_data):
        config_data["promotion"]["minimum_completed_blocks"] = 4
        config_data["promotion"]["minimum_improved_first_three_blocks"] = 4

    @staticmethod
    def set_two_completed_blocks(config_data):
        config_data["promotion"]["minimum_completed_blocks"] = 2

    @staticmethod
    def zero_represented_games(config_data):
        config_data["promotion"]["sensitivity"]["minimum_represented_games"] = 0

    @staticmethod
    def zero_remaining_games(config_data):
        config_data["promotion"]["sensitivity"]["minimum_remaining_games"] = 0

    @staticmethod
    def exceed_aggregate_percentage(config_data):
        config_data["promotion"]["aggregate_c_rate_improvement_percentage_points"] = 101.0

    @staticmethod
    def set_non_finite_regression(config_data):
        config_data["promotion"]["maximum_block_regression_percentage_points"] = math.nan

    @staticmethod
    def set_negative_sensitivity_margin(config_data):
        config_data["promotion"]["sensitivity"]["c_rate_margin_percentage_points"] = -0.1

    @staticmethod
    def clear_schema_version(config_data):
        config_data["schema_version"] = ""

    @staticmethod
    def set_invalid_schema_format(config_data):
        config_data["schema_version"] = "v2"

    @staticmethod
    def set_unsupported_schema_version(config_data):
        config_data["schema_version"] = "2.1"

    @staticmethod
    def remove_path(config_data, path):
        target = config_data
        for segment in path[:-1]:
            target = target[segment]
        del target[path[-1]]

    @staticmethod
    def temporary_config(content):
        temporary_directory = tempfile.TemporaryDirectory()
        path = Path(temporary_directory.name) / "model_v2.yaml"
        path.write_text(content, encoding="utf-8")

        class TemporaryConfigPath:
            def __enter__(self):
                return path

            def __exit__(self, *args):
                temporary_directory.cleanup()

        return TemporaryConfigPath()


if __name__ == "__main__":
    unittest.main()
