from copy import deepcopy
from dataclasses import replace
from datetime import date, datetime, timedelta
import hashlib
import json
from pathlib import Path
import subprocess
import unittest

import analysis_tools.model_v2.handoff_residual as handoff_module
import analysis_tools.model_v2.simulation as simulation_module
from analysis_tools.model_v2.calibration_data import HandoffTrainingRow
from analysis_tools.model_v2.handoff_residual import (
    HandoffResidualArtifact,
    HandoffEvidenceError,
    HandoffResidualRevisionError,
    compile_handoff_evidence,
    fit_handoff_residual,
    load_handoff_residual,
)


FIRST_PITCH = "2026-07-21T18:30:00+09:00"
REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
REVISION = handoff_module.calibration_builder_revision(require_clean=False)


def starter(expected_outs=14.5):
    return {
        "team_id": "HOME",
        "expected_outs": expected_outs,
        "scheduled_first_pitch": FIRST_PITCH,
    }


def reliever(
    player_id,
    *,
    role="trusted_bridge",
    tier="B",
    quality=0.7,
    availability=0.8,
    entry=5.2,
    recent=None,
    season_inherited=20,
    season_scored=5,
    observed=True,
):
    if recent is None:
        recent = [
            {
                "days_ago": 1,
                "pitches": 18,
                "entered_with_runners": 2 if observed else None,
                "inherited_runners_scored": 1 if observed else None,
            }
        ]
    return {
        "player_id": player_id,
        "role": role,
        "tier": tier,
        "component_quality": quality,
        "availability_probability": availability,
        "average_entry_inning": entry,
        "recent_appearances": recent,
        "season_inherited_runners": season_inherited if observed else None,
        "season_inherited_runners_scored": season_scored if observed else None,
        "inherited_runner_fields_observed": observed,
    }


def source(*relievers):
    return {
        "schema_version": "bullpen-handoff-source.v1",
        "team_id": "HOME",
        "as_of": "2026-07-21T08:00:00+09:00",
        "relievers": list(relievers),
    }


def priors():
    return {
        "tier_appearance_probability": {
            inning: {"A": 0.1, "B": 0.7, "C": 0.15, "D": 0.05}
            for inning in range(5, 10)
        },
        "league_inherited_runner_score_rate": 0.3,
        "inherited_runner_prior_strength": 10.0,
        "prior_candidate_availability": 0.65,
        "prior_candidate_quality": 0.5,
    }


def training_row(
    index,
    *,
    game_date=None,
    official_runs=None,
    base_runs=0.5,
    starter_outs=12,
    label_as_of=None,
):
    game_date = game_date or date(2024, 4, 1) + timedelta(days=index)
    first_pitch = datetime.fromisoformat(
        f"{game_date.isoformat()}T18:30:00+09:00"
    )
    return HandoffTrainingRow(
        "handoff-training-row.v1",
        f"{game_date:%Y%m%d}-AWY-HOM",
        game_date,
        first_pitch,
        ("sha256:" + hashlib.sha256(f"source-{index}".encode()).hexdigest(),),
        first_pitch - timedelta(hours=2),
        label_as_of or first_pitch + timedelta(hours=4),
        (),
        "HOME",
        starter_outs,
        min(3, max(0, 15 - starter_outs)),
        index % 4 if official_runs is None else official_runs,
        base_runs,
    )


def training_rows():
    return tuple(training_row(index) for index in range(24))


def rehash_artifact(artifact):
    value = deepcopy(artifact)
    value.pop("sha256", None)
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    artifact["sha256"] = "sha256:" + hashlib.sha256(encoded).hexdigest()


class HandoffResidualFitTest(unittest.TestCase):
    def test_target_is_official_bridge_runs_minus_unchanged_base_offset(self):
        rows = training_rows()
        artifact = fit_handoff_residual(rows, revision=REVISION, seed=20260910)

        expected = sum(
            row.official_bridge_runs - row.base_bridge_expected_runs
            for row in rows
        ) / len(rows)
        self.assertEqual(
            artifact["target_definition"],
            "official_bridge_runs_minus_existing_bridge_mean_same_exposure",
        )
        self.assertAlmostEqual(artifact["training_residual_mean_runs"], expected)

    def test_runtime_parameters_are_fitted_per_unit_handoff_exposure(self):
        rows = tuple(
            training_row(
                index,
                official_runs=1,
                base_runs=0.5 if index % 2 == 0 else 0.0,
                starter_outs=12 if index % 2 == 0 else 9,
            )
            for index in range(24)
        )

        artifact = fit_handoff_residual(rows, revision=REVISION, seed=19)

        self.assertEqual(
            artifact["parameter_scale"], "per_unit_handoff_exposure"
        )
        self.assertAlmostEqual(artifact["training_residual_mean_runs"], 0.75)
        self.assertAlmostEqual(
            artifact["residual_mean_delta_runs"],
            len(rows) / (len(rows) + artifact["shrinkage_strength"]),
        )

    def test_validation_labels_cannot_change_artifact_bytes(self):
        training = list(training_rows())
        validation_date = date(2026, 4, 1)
        validation = [
            training_row(100 + index, game_date=validation_date + timedelta(days=index))
            for index in range(8)
        ]
        changed = [
            training_row(
                100 + index,
                game_date=validation_date + timedelta(days=index),
                official_runs=25,
            )
            for index in range(8)
        ]

        first = fit_handoff_residual(
            tuple(training + validation), revision=REVISION, seed=91
        )
        second = fit_handoff_residual(
            tuple(training + changed), revision=REVISION, seed=91
        )
        self.assertEqual(
            json.dumps(first, sort_keys=True, separators=(",", ":")),
            json.dumps(second, sort_keys=True, separators=(",", ":")),
        )

    def test_forward_folds_exclude_labels_unavailable_at_validation_cutoff(self):
        rows = list(training_rows())
        first_validation_pitch = rows[9].scheduled_first_pitch
        delayed = replace(rows[0], label_as_of=first_validation_pitch)
        rows[0] = delayed

        folds = handoff_module._temporal_folds(rows)

        self.assertEqual(len(folds), 3)
        self.assertNotIn(delayed, folds[0][0])
        self.assertIn(delayed, folds[1][0])

    def test_fit_rejects_noncurrent_real_implementation_revision(self):
        real_revisions = subprocess.run(
            ["git", "rev-list", "--all"],
            cwd=REPOSITORY_ROOT,
            text=True,
            capture_output=True,
            check=True,
        ).stdout.splitlines()
        noncurrent_revision = next(
            revision for revision in real_revisions if revision != REVISION
        )

        with self.assertRaisesRegex(ValueError, "current calibration builder"):
            fit_handoff_residual(
                training_rows(), revision=noncurrent_revision, seed=7
            )

    def test_artifact_loader_is_exact_and_rejects_unknown_fields(self):
        artifact = fit_handoff_residual(training_rows(), revision=REVISION, seed=7)
        created_at = datetime.fromisoformat(artifact["created_at"])
        loaded = load_handoff_residual(
            artifact,
            scheduled_first_pitch=created_at + timedelta(days=1),
            max_age_days=365,
        )
        self.assertIsInstance(loaded, HandoffResidualArtifact)
        self.assertEqual(loaded.sha256, artifact["sha256"])

        unknown = deepcopy(artifact)
        unknown["unexpected"] = True
        rehash_artifact(unknown)
        with self.assertRaisesRegex(ValueError, "fields"):
            load_handoff_residual(
                unknown,
                scheduled_first_pitch=created_at + timedelta(days=1),
                max_age_days=365,
            )

    def test_artifact_loader_rejects_resealed_stale_builder_revision(self):
        artifact = fit_handoff_residual(training_rows(), revision=REVISION, seed=7)
        created_at = datetime.fromisoformat(artifact["created_at"])
        artifact["implementation_revision"] = (
            "0" * 40 if REVISION != "0" * 40 else "1" * 40
        )
        rehash_artifact(artifact)

        with self.assertRaisesRegex(
            HandoffResidualRevisionError, "current.*builder revision"
        ):
            load_handoff_residual(
                artifact,
                scheduled_first_pitch=created_at + timedelta(days=1),
                max_age_days=365,
            )

    def test_artifact_loader_requires_empty_feature_names(self):
        artifact = fit_handoff_residual(training_rows(), revision=REVISION, seed=7)
        created_at = datetime.fromisoformat(artifact["created_at"])

        for feature_name in (
            "existing_bridge_runs",
            "base_bridge_expected_runs",
            "replacement_quality_drop",
        ):
            with self.subTest(feature_name=feature_name):
                invalid = deepcopy(artifact)
                invalid["feature_names"] = [feature_name]
                rehash_artifact(invalid)
                with self.assertRaisesRegex(ValueError, "feature_names"):
                    load_handoff_residual(
                        invalid,
                        scheduled_first_pitch=created_at + timedelta(days=1),
                        max_age_days=365,
                    )

    def test_artifact_loader_requires_unit_scale_and_frozen_fit_choices(self):
        artifact = fit_handoff_residual(training_rows(), revision=REVISION, seed=7)
        created_at = datetime.fromisoformat(artifact["created_at"])
        self.assertEqual(
            artifact["parameter_scale"], "per_unit_handoff_exposure"
        )

        cases = (
            ("parameter_scale", "same_exposure"),
            ("shrinkage_strength", 5.0),
            ("tail_quantile", 0.75),
            ("forward_fold_count", 2),
            ("eligible_rows", 10_001),
            ("seed", -1),
            ("seed", 2**64),
        )
        for field, value in cases:
            with self.subTest(field=field, value=value):
                invalid = deepcopy(artifact)
                invalid[field] = value
                rehash_artifact(invalid)
                with self.assertRaises(ValueError):
                    load_handoff_residual(
                        invalid,
                        scheduled_first_pitch=created_at + timedelta(days=1),
                        max_age_days=365,
                    )

    def test_artifact_loader_accepts_exact_runtime_numeric_edges(self):
        artifact = fit_handoff_residual(training_rows(), revision=REVISION, seed=7)
        created_at = datetime.fromisoformat(artifact["created_at"])
        artifact["training_residual_mean_runs"] = 100.0
        artifact["residual_mean_delta_runs"] = 30.0
        artifact["residual_sigma_delta"] = 0.11
        artifact["residual_upper_tail_probability"] = 1.0
        artifact["residual_cluster_increment_runs"] = 30.0
        artifact["fitted_bounds"] = {
            "residual_mean_delta_runs": {"lower": -30.0, "upper": 30.0},
            "residual_sigma_delta": {"lower": 0.0, "upper": 0.11},
            "residual_upper_tail_probability": {"lower": 0.0, "upper": 1.0},
            "residual_cluster_increment_runs": {"lower": 0.0, "upper": 30.0},
        }
        rehash_artifact(artifact)

        loaded = load_handoff_residual(
            artifact,
            scheduled_first_pitch=created_at + timedelta(days=1),
            max_age_days=365,
        )

        self.assertEqual(loaded.training_residual_mean_runs, 100.0)
        self.assertEqual(loaded.residual_mean_delta_runs, 30.0)
        self.assertEqual(loaded.residual_sigma_delta, 0.11)
        self.assertEqual(loaded.residual_upper_tail_probability, 1.0)
        self.assertEqual(loaded.residual_cluster_increment_runs, 30.0)

        artifact["training_residual_mean_runs"] = -100.0
        artifact["residual_mean_delta_runs"] = -30.0
        rehash_artifact(artifact)
        loaded = load_handoff_residual(
            artifact,
            scheduled_first_pitch=created_at + timedelta(days=1),
            max_age_days=365,
        )
        self.assertEqual(loaded.training_residual_mean_runs, -100.0)
        self.assertEqual(loaded.residual_mean_delta_runs, -30.0)

    def test_artifact_loader_rejects_values_outside_runtime_numeric_domains(self):
        artifact = fit_handoff_residual(training_rows(), revision=REVISION, seed=7)
        created_at = datetime.fromisoformat(artifact["created_at"])
        artifact["fitted_bounds"] = {
            "residual_mean_delta_runs": {"lower": -30.0, "upper": 30.0},
            "residual_sigma_delta": {"lower": 0.0, "upper": 0.11},
            "residual_upper_tail_probability": {"lower": 0.0, "upper": 1.0},
            "residual_cluster_increment_runs": {"lower": 0.0, "upper": 30.0},
        }
        cases = (
            ("training_residual_mean_runs", 100.000001),
            ("training_residual_mean_runs", -100.000001),
            ("training_residual_mean_runs", 1e308),
            ("residual_mean_delta_runs", 30.000001),
            ("residual_mean_delta_runs", -30.000001),
            ("residual_mean_delta_runs", 1e308),
            ("residual_sigma_delta", 0.110001),
            ("residual_sigma_delta", 1e308),
            ("residual_upper_tail_probability", 1.000001),
            ("residual_upper_tail_probability", 1e308),
            ("residual_cluster_increment_runs", 30.000001),
            ("residual_cluster_increment_runs", 1e308),
        )
        for field, value in cases:
            with self.subTest(field=field, value=value):
                invalid = deepcopy(artifact)
                invalid[field] = value
                rehash_artifact(invalid)
                with self.assertRaises(ValueError):
                    load_handoff_residual(
                        invalid,
                        scheduled_first_pitch=created_at + timedelta(days=1),
                        max_age_days=365,
                    )

    def test_artifact_loader_rejects_fitted_bounds_outside_runtime_domains(self):
        artifact = fit_handoff_residual(training_rows(), revision=REVISION, seed=7)
        created_at = datetime.fromisoformat(artifact["created_at"])
        valid_bounds = {
            "residual_mean_delta_runs": {"lower": -30.0, "upper": 30.0},
            "residual_sigma_delta": {"lower": 0.0, "upper": 0.11},
            "residual_upper_tail_probability": {"lower": 0.0, "upper": 1.0},
            "residual_cluster_increment_runs": {"lower": 0.0, "upper": 30.0},
        }
        cases = (
            ("residual_mean_delta_runs", "lower", -30.000001),
            ("residual_mean_delta_runs", "upper", 30.000001),
            ("residual_sigma_delta", "lower", 0.110001),
            ("residual_sigma_delta", "upper", 0.110001),
            ("residual_upper_tail_probability", "lower", 1.000001),
            ("residual_upper_tail_probability", "upper", 1.000001),
            ("residual_cluster_increment_runs", "lower", 30.000001),
            ("residual_cluster_increment_runs", "upper", 30.000001),
            ("residual_mean_delta_runs", "upper", 1e308),
            ("residual_sigma_delta", "upper", 1e308),
            ("residual_upper_tail_probability", "upper", 1e308),
            ("residual_cluster_increment_runs", "upper", 1e308),
        )
        for field, endpoint, value in cases:
            with self.subTest(field=field, endpoint=endpoint, value=value):
                invalid = deepcopy(artifact)
                invalid["fitted_bounds"] = deepcopy(valid_bounds)
                invalid["fitted_bounds"][field][endpoint] = value
                if endpoint == "lower" and value > valid_bounds[field]["upper"]:
                    invalid["fitted_bounds"][field]["upper"] = value
                with self.assertRaises(ValueError):
                    handoff_module._parse_bounds(invalid["fitted_bounds"])
                rehash_artifact(invalid)
                with self.assertRaises(ValueError):
                    load_handoff_residual(
                        invalid,
                        scheduled_first_pitch=created_at + timedelta(days=1),
                        max_age_days=365,
                    )

    def test_extreme_fit_is_bounded_loadable_and_accepted_by_simulator(self):
        rows = tuple(
            training_row(
                index,
                official_runs=100 if index % 10 == 0 else 0,
                base_runs=0.0,
                starter_outs=14,
            )
            for index in range(100)
        )

        artifact = fit_handoff_residual(rows, revision=REVISION, seed=7)

        self.assertEqual(artifact["residual_mean_delta_runs"], 30.0)
        self.assertEqual(artifact["residual_sigma_delta"], 0.11)
        self.assertEqual(artifact["residual_cluster_increment_runs"], 30.0)
        expected_limits = {
            "residual_mean_delta_runs": (-30.0, 30.0),
            "residual_sigma_delta": (0.0, 0.11),
            "residual_upper_tail_probability": (0.0, 1.0),
            "residual_cluster_increment_runs": (0.0, 30.0),
        }
        self.assertEqual(
            dict(getattr(handoff_module, "HANDOFF_RUNTIME_PARAMETER_LIMITS", {})),
            expected_limits,
        )
        for name, bounds in artifact["fitted_bounds"].items():
            self.assertGreaterEqual(bounds["lower"], expected_limits[name][0])
            self.assertLessEqual(bounds["upper"], expected_limits[name][1])

        created_at = datetime.fromisoformat(artifact["created_at"])
        loaded = load_handoff_residual(
            artifact,
            scheduled_first_pitch=created_at + timedelta(days=1),
            max_age_days=365,
        )
        runtime = loaded.runtime_values(
            {
                "handoff_residual_mean_min": -600.0,
                "handoff_residual_mean_max": 600.0,
                "handoff_residual_sigma_max": 1200.0,
                "handoff_upper_tail_probability_max": 1.0,
                "handoff_cluster_increment_runs_max": 1200.0,
            }
        )
        self.assertEqual(runtime["residual_mean_delta_runs"], 30.0)
        self.assertEqual(runtime["residual_sigma_delta"], 0.11)
        self.assertEqual(runtime["residual_cluster_increment_runs"], 30.0)

        terms = simulation_module._handoff_runtime_terms(
            {"bridge_runs": 0.0, "handoff_cluster": runtime},
            1.5,
            0.0,
        )
        self.assertGreaterEqual(terms["noncluster_mean"], 0.0)

    def test_fit_and_loader_close_integer_overflow_as_value_error(self):
        huge = 10**10_000
        for field in ("official_bridge_runs", "base_bridge_expected_runs"):
            with self.subTest(field=field):
                rows = list(training_rows())
                object.__setattr__(rows[0], field, huge)
                with self.assertRaises(ValueError):
                    fit_handoff_residual(rows, revision=REVISION, seed=7)

        with self.assertRaises(ValueError):
            fit_handoff_residual(
                training_rows(), revision=REVISION, seed=10**100
            )

        artifact = fit_handoff_residual(training_rows(), revision=REVISION, seed=7)
        created_at = datetime.fromisoformat(artifact["created_at"])
        with self.assertRaises(ValueError):
            load_handoff_residual(
                artifact,
                scheduled_first_pitch=created_at + timedelta(days=1),
                max_age_days=huge,
            )

    def test_runtime_values_use_narrower_artifact_and_yaml_bounds(self):
        artifact = fit_handoff_residual(training_rows(), revision=REVISION, seed=11)
        created_at = datetime.fromisoformat(artifact["created_at"])
        loaded = load_handoff_residual(
            artifact,
            scheduled_first_pitch=created_at + timedelta(days=1),
            max_age_days=365,
        )
        fitted_mean = loaded.residual_mean_delta_runs
        fitted_lower = loaded.fitted_bounds["residual_mean_delta_runs"]["lower"]
        yaml_mean_max = (fitted_lower + fitted_mean) / 2.0
        caps = {
            "handoff_residual_mean_min": -1.0,
            "handoff_residual_mean_max": yaml_mean_max,
            "handoff_residual_sigma_max": 2.0,
            "handoff_upper_tail_probability_max": 0.5,
            "handoff_cluster_increment_runs_max": 3.0,
        }
        values = loaded.runtime_values(caps)
        for name, value in values.items():
            self.assertGreaterEqual(value, loaded.fitted_bounds[name]["lower"])
            self.assertLessEqual(value, loaded.fitted_bounds[name]["upper"])
        self.assertGreaterEqual(values["residual_mean_delta_runs"], -1.0)
        self.assertEqual(values["residual_mean_delta_runs"], yaml_mean_max)
        self.assertLessEqual(values["residual_sigma_delta"], 0.11)
        self.assertLessEqual(values["residual_upper_tail_probability"], 0.5)
        self.assertLessEqual(values["residual_cluster_increment_runs"], 3.0)


class HandoffSourceSchemaTest(unittest.TestCase):
    def test_accepts_exact_schema_and_rejects_unknown_fields(self):
        result = compile_handoff_evidence(
            starter(), source(reliever("rp-a"), reliever("rp-b")), priors()
        )
        self.assertEqual(result["evidence"]["eligible_bridge_relief_count"], 2)

        invalid = source(reliever("rp-a"), reliever("rp-b"))
        invalid["relievers"][0]["unexpected"] = True
        with self.assertRaisesRegex(HandoffEvidenceError, "unknown.*unexpected"):
            compile_handoff_evidence(starter(), invalid, priors())

    def test_validates_finite_ranges_and_count_coherence(self):
        cases = []
        bad_quality = reliever("rp-a")
        bad_quality["component_quality"] = float("nan")
        cases.append(bad_quality)
        bad_entry = reliever("rp-a")
        bad_entry["average_entry_inning"] = 9.1
        cases.append(bad_entry)
        bad_counts = reliever("rp-a")
        bad_counts["recent_appearances"][0]["inherited_runners_scored"] = 3
        cases.append(bad_counts)
        for invalid in cases:
            with self.subTest(invalid=invalid):
                with self.assertRaises(HandoffEvidenceError):
                    compile_handoff_evidence(starter(), source(invalid), priors())

    def test_only_an_absent_schema_key_uses_historical_fallback(self):
        historical = source(reliever("rp-a"))
        historical.pop("schema_version")
        self.assertEqual(
            compile_handoff_evidence(starter(), historical, priors())["status"],
            "prior_only",
        )

        for invalid_schema in (None, "bullpen-handoff-source.v2"):
            explicit = deepcopy(historical)
            explicit["schema_version"] = invalid_schema
            with self.subTest(schema_version=invalid_schema):
                with self.assertRaisesRegex(HandoffEvidenceError, "schema_version"):
                    compile_handoff_evidence(starter(), explicit, priors())

        unknown = source(reliever("rp-a"))
        unknown["unexpected"] = True
        with self.assertRaisesRegex(HandoffEvidenceError, "unknown.*unexpected"):
            compile_handoff_evidence(starter(), unknown, priors())

    def test_historical_fallback_requires_minimum_legacy_structure(self):
        valid = source(reliever("rp-a"))
        valid.pop("schema_version")
        without_team_starter = starter()
        without_team_starter.pop("team_id")
        self.assertEqual(
            compile_handoff_evidence(without_team_starter, valid, priors())["status"],
            "prior_only",
        )

        compatible = (
            {
                "team_id": "HOME",
                "relievers": [
                    {
                        "player_id": "rp-role-alias",
                        "role": "closer_setup",
                        "historical_metadata": "preserved",
                    }
                ],
                "historical_metadata": {"provider": "legacy"},
            },
            {
                "team_id": "HOME",
                "relievers": [{"player_id": "rp-tier", "role_tier": "a"}],
            },
            {
                "team_id": "HOME",
                "relievers": [
                    {"player_id": "rp-legacy-tier", "role_tier": "core"}
                ],
            },
        )
        for historical in compatible:
            with self.subTest(historical=historical):
                self.assertEqual(
                    compile_handoff_evidence(starter(), historical, priors())["status"],
                    "prior_only",
                )

        for damaged in (
            {"unexpected": 1},
            {"team_id": "", "relievers": [{"player_id": "rp-a", "role": "middle"}]},
            {"team_id": "HOME", "relievers": []},
            {"team_id": "HOME", "relievers": "not-a-sequence"},
            {"team_id": "HOME", "relievers": ["not-a-row"]},
            {"team_id": "HOME", "relievers": [{}]},
            {"team_id": "HOME", "relievers": [{"player_id": ""}]},
            {
                "team_id": "HOME",
                "relievers": [{"player_id": "rp-a", "role": "unknown-role"}],
            },
            {
                "team_id": "HOME",
                "relievers": [{"player_id": "rp-a", "role_tier": "E"}],
            },
            {
                "team_id": "HOME",
                "relievers": [
                    {"player_id": "rp-a", "role": "middle"},
                    {"player_id": "rp-a", "role_tier": "core"},
                ],
            },
        ):
            with self.subTest(damaged=damaged):
                with self.assertRaises(HandoffEvidenceError):
                    compile_handoff_evidence(starter(), damaged, priors())

    def test_huge_integer_uses_handoff_domain_error(self):
        for invalid in (True, float("inf"), 10**10000):
            invalid_starter = starter()
            invalid_starter["expected_outs"] = invalid
            with self.subTest(invalid_type=type(invalid).__name__):
                with self.assertRaises(HandoffEvidenceError):
                    compile_handoff_evidence(invalid_starter, {}, priors())

    def test_source_backed_counts_have_a_conservative_upper_bound(self):
        above_limit = 1_000_001

        at_limit = reliever(
            "rp-limit",
            recent=[
                {
                    "days_ago": 1,
                    "pitches": 1_000_000,
                    "entered_with_runners": 1_000_000,
                    "inherited_runners_scored": 0,
                }
            ],
            season_inherited=1_000_000,
            season_scored=0,
        )
        bounded = compile_handoff_evidence(
            starter(), source(at_limit), priors()
        )
        self.assertEqual(
            bounded["evidence"]["candidate_pair"][0][
                "workload_pitches_previous_3_days"
            ],
            1_000_000,
        )

        def days_ago(row):
            row["recent_appearances"][0]["days_ago"] = above_limit

        def pitches(row):
            row["recent_appearances"][0]["pitches"] = 10**10000

        def recent_inherited(row):
            row["recent_appearances"][0]["entered_with_runners"] = above_limit
            row["season_inherited_runners"] = above_limit

        def recent_scored(row):
            row["recent_appearances"][0]["entered_with_runners"] = above_limit
            row["recent_appearances"][0]["inherited_runners_scored"] = above_limit
            row["season_inherited_runners"] = above_limit
            row["season_inherited_runners_scored"] = above_limit

        def season_inherited(row):
            row["season_inherited_runners"] = above_limit

        def season_scored(row):
            row["season_inherited_runners"] = above_limit
            row["season_inherited_runners_scored"] = above_limit

        for label, mutate in (
            ("days_ago", days_ago),
            ("pitches", pitches),
            ("recent_inherited", recent_inherited),
            ("recent_scored", recent_scored),
            ("season_inherited", season_inherited),
            ("season_scored", season_scored),
        ):
            invalid = reliever("rp-a")
            mutate(invalid)
            with self.subTest(field=label):
                with self.assertRaises(HandoffEvidenceError):
                    compile_handoff_evidence(starter(), source(invalid), priors())

    def test_source_backed_role_and_tier_must_be_consistent(self):
        valid_roles = {
            "closer": "A",
            "fireman": "A",
            "high_leverage": "A",
            "primary_setup": "A",
            "setup": "A",
            "trusted_bridge": "B",
            "middle": "C",
            "long": "C",
            "bulk": "C",
            "conditional": "C",
            "mop_up": "D",
            "low_leverage": "D",
        }
        for role, tier in valid_roles.items():
            with self.subTest(role=role, tier=tier):
                result = compile_handoff_evidence(
                    starter(), source(reliever("rp-a", role=role, tier=tier)), priors()
                )
                self.assertEqual(result["status"], "source_backed")

        for role, tier in (
            ("closer", "D"),
            ("middle", "B"),
            ("trusted_bridge", "A"),
            ("mop_up", "C"),
        ):
            with self.subTest(role=role, tier=tier):
                with self.assertRaisesRegex(HandoffEvidenceError, "role.*tier"):
                    compile_handoff_evidence(
                        starter(),
                        source(reliever("rp-a", role=role, tier=tier)),
                        priors(),
                    )

    def test_non_string_unknown_keys_use_domain_error(self):
        invalid = source(reliever("rp-a"))
        invalid[7] = "unexpected"
        with self.assertRaisesRegex(HandoffEvidenceError, "unknown"):
            compile_handoff_evidence(starter(), invalid, priors())

    def test_missing_inherited_fields_remain_missing_and_use_nonzero_league_prior(self):
        missing = reliever("rp-a", observed=False)
        result = compile_handoff_evidence(starter(), source(missing), priors())
        evidence = result["evidence"]

        self.assertFalse(evidence["inherited_runner_fields_observed"])
        self.assertEqual(evidence["inherited_runner_sample"], 0)
        self.assertEqual(evidence["inherited_runner_rate"], 0.3)
        self.assertEqual(evidence["inherited_runner_prior_source"], "training_league")
        candidate = evidence["candidate_pair"][0]
        self.assertIsNone(candidate["season_inherited_runners"])
        self.assertIsNone(candidate["season_inherited_runners_scored"])
        self.assertIsNone(candidate["recent_entered_with_runners"])
        self.assertIsNone(candidate["recent_inherited_runners_scored"])

    def test_recent_form_shrinks_to_season_before_league_prior(self):
        hot = reliever(
            "rp-a",
            recent=[
                {
                    "days_ago": 2,
                    "pitches": 15,
                    "entered_with_runners": 4,
                    "inherited_runners_scored": 4,
                }
            ],
            season_inherited=20,
            season_scored=4,
        )
        result = compile_handoff_evidence(starter(), source(hot), priors())
        candidate = result["evidence"]["candidate_pair"][0]

        self.assertEqual(candidate["inherited_runner_prior_source"], "season_to_date")
        self.assertGreater(candidate["shrunk_inherited_runner_rate"], 0.2)
        self.assertLess(candidate["shrunk_inherited_runner_rate"], 1.0)


class HandoffTemporalWindowTest(unittest.TestCase):
    def test_windows_are_kst_calendar_days_before_first_pitch(self):
        appearances = [
            {
                "days_ago": day,
                "pitches": day,
                "entered_with_runners": 1,
                "inherited_runners_scored": 0,
            }
            for day in (1, 3, 4, 30, 31)
        ]
        result = compile_handoff_evidence(
            starter(), source(reliever("rp-a", recent=appearances)), priors()
        )
        candidate = result["evidence"]["candidate_pair"][0]

        self.assertEqual(candidate["workload_pitches_previous_3_days"], 4)
        self.assertEqual(candidate["inherited_runner_appearances_previous_30_days"], 4)
        self.assertEqual(
            result["evidence"]["workload_window"],
            {"start": "2026-07-18", "end": "2026-07-20", "as_of": FIRST_PITCH},
        )
        self.assertEqual(
            result["evidence"]["inherited_runner_window"],
            {"start": "2026-06-21", "end": "2026-07-20", "as_of": FIRST_PITCH},
        )

    def test_rejects_same_day_future_and_source_at_or_after_first_pitch(self):
        future_appearance = reliever(
            "rp-a",
            recent=[
                {
                    "days_ago": 0,
                    "pitches": 10,
                    "entered_with_runners": 1,
                    "inherited_runners_scored": 0,
                }
            ],
        )
        with self.assertRaisesRegex(HandoffEvidenceError, "days_ago"):
            compile_handoff_evidence(starter(), source(future_appearance), priors())

        for timestamp in (FIRST_PITCH, "2026-07-21T19:00:00+09:00"):
            invalid = source(reliever("rp-a"))
            invalid["as_of"] = timestamp
            with self.subTest(timestamp=timestamp):
                with self.assertRaisesRegex(HandoffEvidenceError, "before first pitch"):
                    compile_handoff_evidence(starter(), invalid, priors())

    def test_rejects_non_kst_or_future_first_pitch_evidence(self):
        invalid = source(reliever("rp-a"))
        invalid["as_of"] = "2026-07-20T14:00:00+00:00"
        with self.assertRaisesRegex(HandoffEvidenceError, "KST"):
            compile_handoff_evidence(starter(), invalid, priors())

    def test_rejects_same_date_appearance_as_source_but_accepts_game_day_snapshot(self):
        forged = source(reliever("rp-a"))
        forged["as_of"] = "2026-07-20T00:00:00+09:00"
        with self.assertRaisesRegex(HandoffEvidenceError, "appearance.*source as_of"):
            compile_handoff_evidence(starter(), forged, priors())

        same_game_day = source(reliever("rp-a"))
        same_game_day["as_of"] = "2026-07-21T08:00:00+09:00"
        result = compile_handoff_evidence(starter(), same_game_day, priors())
        self.assertEqual(result["status"], "source_backed")
        self.assertEqual(
            result["evidence"]["season_role_quality_as_of"],
            "2026-07-21T08:00:00+09:00",
        )


class HandoffInningAndRankingTest(unittest.TestCase):
    def test_discrete_handoff_boundaries(self):
        expected = {
            14.5: (4, 5, 0.5),
            15.0: (5, 6, 3.0),
            18.0: (6, 7, 3.0),
            27.0: (9, 9, 0.0),
        }
        for outs, values in expected.items():
            with self.subTest(outs=outs):
                evidence = compile_handoff_evidence(
                    starter(outs), source(reliever("rp-a")), priors()
                )["evidence"]
                self.assertEqual(evidence["completed_innings"], values[0])
                self.assertEqual(evidence["projected_handoff_inning"], values[1])
                self.assertEqual(evidence["expected_outs_remaining"], values[2])

    def test_source_backed_team_lineage_must_match(self):
        matching = compile_handoff_evidence(
            starter(), source(reliever("rp-a")), priors()
        )
        self.assertEqual(matching["evidence"]["team_id"], "HOME")

        mismatched = starter()
        mismatched["team_id"] = "AWAY"
        with self.assertRaisesRegex(HandoffEvidenceError, "team_id.*match"):
            compile_handoff_evidence(
                mismatched, source(reliever("rp-a")), priors()
            )

        missing = starter()
        missing.pop("team_id")
        with self.assertRaisesRegex(HandoffEvidenceError, "team_id"):
            compile_handoff_evidence(missing, source(reliever("rp-a")), priors())

    def test_full_game_completion_has_no_remaining_handoff_outs_or_activation(self):
        cluster = compile_handoff_evidence(
            starter(27.0), source(reliever("rp-a")), priors()
        )
        self.assertEqual(cluster["evidence"]["expected_outs_remaining"], 0.0)
        for field in (
            "residual_mean_delta_runs",
            "residual_sigma_delta",
            "residual_upper_tail_probability",
            "residual_cluster_increment_runs",
        ):
            self.assertEqual(cluster[field], 0.0)

    def test_early_handoff_uses_inning_five_mixture(self):
        evidence = compile_handoff_evidence(
            starter(9.0), source(reliever("rp-a")), priors()
        )["evidence"]
        self.assertEqual(evidence["projected_handoff_inning"], 4)
        self.assertEqual(evidence["tier_mixture_inning"], 5)
        self.assertTrue(evidence["early_entry"])

    def test_candidate_ranking_uses_declared_lexicographic_order(self):
        custom_priors = priors()
        custom_priors["tier_appearance_probability"][5] = {
            "A": 0.1,
            "B": 0.8,
            "C": 0.8,
            "D": 0.05,
        }
        arms = [
            reliever(
                "tier-low",
                role="closer",
                tier="A",
                entry=5.0,
                quality=1.0,
                availability=1.0,
            ),
            reliever("far", tier="B", entry=7.0, quality=1.0, availability=1.0),
            reliever(
                "z-quality",
                role="middle",
                tier="C",
                entry=5.5,
                quality=0.7,
                availability=0.8,
            ),
            reliever(
                "a-quality",
                role="middle",
                tier="C",
                entry=5.5,
                quality=0.7,
                availability=0.8,
            ),
            reliever("best", tier="B", entry=5.1, quality=0.6, availability=0.7),
            reliever("unavailable", tier="B", entry=5.0, quality=1.0, availability=0.0),
        ]
        evidence = compile_handoff_evidence(
            starter(14.5), source(*arms), custom_priors
        )["evidence"]

        self.assertEqual(
            [row["player_id"] for row in evidence["candidate_pair"]],
            ["best", "a-quality"],
        )
        self.assertNotIn("unavailable", evidence["eligible_player_ids"])

    def test_fewer_than_two_candidates_use_prior_only_and_lower_confidence(self):
        one = compile_handoff_evidence(
            starter(), source(reliever("only")), priors()
        )
        two = compile_handoff_evidence(
            starter(), source(reliever("one"), reliever("two")), priors()
        )

        self.assertTrue(one["evidence"]["candidate_pair"][1]["prior_only"])
        self.assertLess(one["confidence"], two["confidence"])

    def test_partial_candidate_missingness_contributes_its_league_prior(self):
        custom_priors = priors()
        custom_priors["league_inherited_runner_score_rate"] = 0.8
        observed = reliever(
            "a-observed",
            quality=1.0,
            availability=1.0,
            recent=[
                {
                    "days_ago": 1,
                    "pitches": 10,
                    "entered_with_runners": 2,
                    "inherited_runners_scored": 0,
                }
            ],
            season_inherited=10,
            season_scored=0,
        )
        missing = reliever(
            "z-missing",
            quality=1.0,
            availability=1.0,
            observed=False,
        )
        evidence = compile_handoff_evidence(
            starter(), source(observed, missing), custom_priors
        )["evidence"]

        observed_rate = evidence["candidate_pair"][0][
            "shrunk_inherited_runner_rate"
        ]
        self.assertEqual(
            evidence["candidate_pair"][1]["shrunk_inherited_runner_rate"], 0.8
        )
        self.assertAlmostEqual(
            evidence["inherited_runner_rate"], (observed_rate + 0.8) / 2
        )

    def test_output_is_deterministic_for_source_order(self):
        a = reliever("a")
        b = reliever("b")
        first = compile_handoff_evidence(starter(), source(a, b), priors())
        second = compile_handoff_evidence(starter(), source(b, a), priors())
        self.assertEqual(first, second)


if __name__ == "__main__":
    unittest.main()
