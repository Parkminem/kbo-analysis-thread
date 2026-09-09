import csv
from collections.abc import Mapping
import math
from pathlib import Path
import unittest
from unittest.mock import patch

from analysis_tools.model_v2.starter import (
    COLLAPSE_PATHS,
    StarterProjectionError,
    _collapse_paths,
    fit_starter_model,
    load_starter_training,
    project_live_starter,
    project_starter,
)
from tests.model_v2.live_test_support import starter_prior_means, starter_profile


FIXTURE = Path(__file__).parents[1] / "fixtures" / "model_v2" / "starter_training.csv"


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


class StarterProjectionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rows = load_starter_training(FIXTURE)
        cls.model = fit_starter_model(cls.rows)

    def test_projection_emits_counts_ip_and_monotonic_exit_bands(self):
        projection = project_starter(
            self.model,
            "stable-sp",
            opponent={"traffic_rate": 0.31, "damage_rate": 0.35},
        )

        for field in (
            "expected_outs",
            "expected_batters_faced",
            "expected_hits",
            "expected_walks_hbp",
            "expected_home_runs",
            "expected_strikeouts",
            "expected_runs",
        ):
            self.assertGreaterEqual(getattr(projection, field), 0.0)
        self.assertAlmostEqual(projection.expected_ip, projection.expected_outs / 3.0)
        self.assertTrue(
            0.0
            <= projection.exit_before_4
            <= projection.exit_before_5
            <= projection.exit_before_6
            <= 1.0
        )

    def test_live_starter_uses_fitted_count_priors(self):
        profile = starter_profile()
        profile.update({"appearances": 2, "outs": 36})

        projection = project_live_starter(
            profile,
            prior_means=starter_prior_means(),
            prior_strength=40.0,
            opponent={"traffic_rate": 0.34, "damage_rate": 0.39},
        )

        self.assertAlmostEqual(projection.expected_outs, (36 + 40 * 15) / 42)
        self.assertLessEqual(projection.exit_before_4, projection.exit_before_6)

    def test_pitcher_only_ratios_ignore_opponent_offense(self):
        profile = starter_profile()
        priors = starter_prior_means()

        ordinary = project_live_starter(
            profile,
            priors,
            40.0,
            {"traffic_rate": 0.25, "damage_rate": 0.25},
        )
        dangerous = project_live_starter(
            profile,
            priors,
            40.0,
            {"traffic_rate": 0.55, "damage_rate": 0.65},
        )

        self.assertEqual(
            ordinary.pitcher_only_traffic_ratio,
            dangerous.pitcher_only_traffic_ratio,
        )
        self.assertEqual(
            ordinary.pitcher_only_damage_ratio,
            dangerous.pitcher_only_damage_ratio,
        )
        self.assertNotEqual(
            ordinary.collapse_probability,
            dangerous.collapse_probability,
        )
        self.assertEqual(
            ordinary.to_dict()["pitcher_only_traffic_ratio"],
            ordinary.pitcher_only_traffic_ratio,
        )
        self.assertEqual(
            ordinary.to_dict()["pitcher_only_damage_ratio"],
            ordinary.pitcher_only_damage_ratio,
        )

    def test_pitcher_only_ratios_use_training_fitted_bounds(self):
        priors = starter_prior_means()
        fitted_bounds = {
            "traffic": {"lower": 0.80, "upper": 1.10},
            "damage": {"lower": 0.75, "upper": 1.20},
        }
        weak = starter_profile()
        weak.update(
            {
                "appearances": 400,
                "outs": 6000,
                "batters_faced": 8800,
                "hits": 0,
                "walks_hbp": 0,
                "home_runs": 0,
                "strikeouts": 2400,
                "runs": 0,
            }
        )
        exposed = dict(weak)
        exposed.update(
            {
                "hits": 8000,
                "walks_hbp": 400,
                "home_runs": 1000,
                "runs": 8000,
            }
        )
        low_damage = dict(weak)
        low_damage.update({"hits": 4000, "runs": 0})
        high_damage = dict(weak)
        high_damage.update({"hits": 1000, "runs": 8000})

        low = project_live_starter(
            weak,
            priors,
            40.0,
            {"traffic_rate": 0.34, "damage_rate": 0.39},
            pitcher_only_ratio_bounds=fitted_bounds,
        )
        high = project_live_starter(
            exposed,
            priors,
            40.0,
            {"traffic_rate": 0.34, "damage_rate": 0.39},
            pitcher_only_ratio_bounds=fitted_bounds,
        )
        damage_floor = project_live_starter(
            low_damage,
            priors,
            40.0,
            {"traffic_rate": 0.34, "damage_rate": 0.39},
            pitcher_only_ratio_bounds=fitted_bounds,
        )
        damage_ceiling = project_live_starter(
            high_damage,
            priors,
            40.0,
            {"traffic_rate": 0.34, "damage_rate": 0.39},
            pitcher_only_ratio_bounds=fitted_bounds,
        )

        self.assertEqual(low.pitcher_only_traffic_ratio, 0.80)
        self.assertEqual(high.pitcher_only_traffic_ratio, 1.10)
        self.assertEqual(damage_floor.pitcher_only_damage_ratio, 0.75)
        self.assertEqual(damage_ceiling.pitcher_only_damage_ratio, 1.20)
        self.assertEqual(low.pitcher_only_ratio_bounds_status, "fitted")

    def test_missing_fitted_ratio_bounds_use_explicit_neutral_compatibility(self):
        projection = project_live_starter(
            starter_profile(),
            starter_prior_means(),
            40.0,
            {"traffic_rate": 0.55, "damage_rate": 0.65},
        )

        self.assertEqual(projection.pitcher_only_traffic_ratio, 1.0)
        self.assertEqual(projection.pitcher_only_damage_ratio, 1.0)
        self.assertEqual(
            projection.pitcher_only_ratio_bounds_status,
            "legacy_neutral",
        )

    def test_starter_model_applies_supplied_fitted_ratio_bounds(self):
        bounds = {
            "traffic": {"lower": 0.92, "upper": 1.08},
            "damage": {"lower": 0.90, "upper": 1.10},
        }
        model = fit_starter_model(
            self.rows,
            pitcher_only_ratio_bounds=bounds,
        )

        projection = project_starter(
            model,
            "stable-sp",
            opponent={"traffic_rate": 0.31, "damage_rate": 0.35},
        )

        self.assertGreaterEqual(projection.pitcher_only_traffic_ratio, 0.92)
        self.assertLessEqual(projection.pitcher_only_traffic_ratio, 1.08)
        self.assertGreaterEqual(projection.pitcher_only_damage_ratio, 0.90)
        self.assertLessEqual(projection.pitcher_only_damage_ratio, 1.10)
        self.assertEqual(projection.pitcher_only_ratio_bounds_status, "fitted")

    def test_live_starter_uses_exit_opportunities_as_exit_denominator(self):
        profile = starter_profile()
        profile.update(
            {
                "appearances": 13,
                "exit_opportunities": 3,
                "exit_before_4": 0,
                "exit_before_5": 1,
                "exit_before_6": 2,
            }
        )
        priors = starter_prior_means()

        projection = project_live_starter(
            profile,
            priors,
            40.0,
            {"traffic_rate": 0.34, "damage_rate": 0.39},
        )

        self.assertEqual(
            projection.exit_before_5,
            (1 + 40 * priors["exit_before_5"]) / 43,
        )

    def test_legacy_exit_triple_uses_appearances_denominator(self):
        profile = starter_profile()
        profile.update(
            {
                "appearances": 12,
                "exit_before_4": 1.5,
                "exit_before_5": 2.5,
                "exit_before_6": 4.0,
            }
        )
        priors = starter_prior_means()

        projection = project_live_starter(
            profile,
            priors,
            40.0,
            {"traffic_rate": 0.34, "damage_rate": 0.39},
        )

        self.assertEqual(
            projection.exit_before_5,
            0.24038461538461536,
        )

    def test_exit_history_does_not_change_count_targets_or_uncertainty(self):
        legacy = starter_profile()
        current = dict(legacy)
        current.update(
            {
                "exit_opportunities": 3,
                "exit_before_4": 0,
                "exit_before_5": 1,
                "exit_before_6": 2,
            }
        )
        args = (
            starter_prior_means(),
            40.0,
            {"traffic_rate": 0.34, "damage_rate": 0.39},
        )

        legacy_projection = project_live_starter(legacy, *args)
        current_projection = project_live_starter(current, *args)

        for field in (
            "expected_outs",
            "expected_batters_faced",
            "expected_hits",
            "expected_walks_hbp",
            "expected_home_runs",
            "expected_strikeouts",
            "expected_runs",
        ):
            self.assertEqual(
                getattr(current_projection, field),
                getattr(legacy_projection, field),
            )
        self.assertEqual(current_projection.uncertainty, legacy_projection.uncertainty)

    def test_missing_or_empty_exit_history_uses_exact_prior_probabilities(self):
        priors = starter_prior_means()
        legacy = starter_profile()
        empty = dict(legacy)
        empty.update(
            {
                "exit_opportunities": 0,
                "exit_before_4": 0,
                "exit_before_5": 0,
                "exit_before_6": 0,
            }
        )

        for profile in (legacy, empty):
            with self.subTest(empty="exit_opportunities" in profile):
                projection = project_live_starter(
                    profile,
                    priors,
                    40.0,
                    {"traffic_rate": 0.34, "damage_rate": 0.39},
                )
                self.assertEqual(projection.exit_before_4, priors["exit_before_4"])
                self.assertEqual(projection.exit_before_5, priors["exit_before_5"])
                self.assertEqual(projection.exit_before_6, priors["exit_before_6"])

    def test_live_starter_rejects_incoherent_exit_history_contracts(self):
        cases = {
            "partial": {"exit_opportunities": 2, "exit_before_4": 0},
            "partial legacy": {"exit_before_4": 0, "exit_before_5": 1},
            "boolean": {
                "exit_opportunities": True,
                "exit_before_4": 0,
                "exit_before_5": 1,
                "exit_before_6": 1,
            },
            "non integer": {
                "exit_opportunities": 2,
                "exit_before_4": 0.0,
                "exit_before_5": 1,
                "exit_before_6": 1,
            },
            "negative": {
                "exit_opportunities": -1,
                "exit_before_4": 0,
                "exit_before_5": 0,
                "exit_before_6": 0,
            },
            "count above opportunities": {
                "exit_opportunities": 2,
                "exit_before_4": 0,
                "exit_before_5": 1,
                "exit_before_6": 3,
            },
            "opportunities above appearances": {
                "exit_opportunities": 13,
                "exit_before_4": 0,
                "exit_before_5": 1,
                "exit_before_6": 2,
            },
            "nonmonotonic": {
                "exit_opportunities": 3,
                "exit_before_4": 2,
                "exit_before_5": 1,
                "exit_before_6": 3,
            },
        }

        for label, values in cases.items():
            with self.subTest(label=label):
                profile = starter_profile()
                profile.update(values)
                with self.assertRaises(StarterProjectionError):
                    project_live_starter(
                        profile,
                        starter_prior_means(),
                        40.0,
                        {"traffic_rate": 0.34, "damage_rate": 0.39},
                    )

    def test_live_starter_rejects_invalid_domain_inputs_cleanly(self):
        profile = starter_profile()
        profile["appearances"] = 0
        with self.assertRaisesRegex(StarterProjectionError, "appearances"):
            project_live_starter(
                profile,
                starter_prior_means(),
                40.0,
                {"traffic_rate": 0.34, "damage_rate": 0.39},
            )

        profile = starter_profile()
        profile["hits"] = math.nan
        with self.assertRaises(StarterProjectionError):
            project_live_starter(
                profile,
                starter_prior_means(),
                40.0,
                {"traffic_rate": 0.34, "damage_rate": 0.39},
            )

    def test_live_starter_rejects_adversarially_incoherent_totals(self):
        profile = starter_profile()
        profile.update(
            {
                "batters_faced": 1,
                "hits": 1000,
                "walks_hbp": 1000,
                "home_runs": 1000,
                "strikeouts": 1000,
            }
        )

        with self.assertRaisesRegex(StarterProjectionError, "batters_faced"):
            project_live_starter(
                profile,
                starter_prior_means(),
                40.0,
                {"traffic_rate": 0.34, "damage_rate": 0.39},
            )

    def test_live_starter_rejects_each_incoherent_count_boundary(self):
        contradictions = {
            "zero batters faced": {"batters_faced": 0},
            "traffic exceeds batters faced": {
                "batters_faced": 81,
                "hits": 61,
                "walks_hbp": 21,
            },
            "home runs exceed hits": {"home_runs": 62},
            "strikeouts exceed batters faced": {"strikeouts": 275},
            "outs exceed batters faced": {"outs": 275},
        }

        for label, values in contradictions.items():
            with self.subTest(label=label):
                profile = starter_profile()
                profile.update(values)
                with self.assertRaises(StarterProjectionError):
                    project_live_starter(
                        profile,
                        starter_prior_means(),
                        40.0,
                        {"traffic_rate": 0.34, "damage_rate": 0.39},
                    )

    def test_live_starter_rejects_runs_above_observed_batters_faced(self):
        profile = starter_profile()
        profile["runs"] = 275

        with self.assertRaisesRegex(StarterProjectionError, "profile.runs"):
            project_live_starter(
                profile,
                starter_prior_means(),
                40.0,
                {"traffic_rate": 0.34, "damage_rate": 0.39},
            )

    def test_live_starter_rejects_incoherent_prior_run_ledger(self):
        contradictions = (
            {"home_runs": 2.0, "runs": 1.0},
            {"runs": 23.0},
        )

        for values in contradictions:
            with self.subTest(values=values):
                priors = starter_prior_means()
                priors.update(values)
                with self.assertRaisesRegex(
                    StarterProjectionError, "prior_means"
                ):
                    project_live_starter(
                        starter_profile(),
                        priors,
                        40.0,
                        {"traffic_rate": 0.34, "damage_rate": 0.39},
                    )

    def test_live_starter_accepts_run_ledger_equal_boundaries(self):
        for runs in (7, 274):
            with self.subTest(runs=runs):
                profile = starter_profile()
                profile.update({"home_runs": 7, "runs": runs})
                projection = project_live_starter(
                    profile,
                    starter_prior_means(),
                    40.0,
                    {"traffic_rate": 0.34, "damage_rate": 0.39},
                )
                self.assertTrue(math.isfinite(projection.expected_runs))

    def test_live_starter_accepts_coherent_equal_boundaries(self):
        profile = starter_profile()
        profile.update(
            {
                "batters_faced": 82,
                "outs": 82,
                "hits": 61,
                "walks_hbp": 21,
                "home_runs": 61,
                "strikeouts": 82,
                "runs": 61,
                "exit_before_4": 0,
                "exit_before_5": 6,
                "exit_before_6": 12,
                "exit_opportunities": 12,
            }
        )

        projection = project_live_starter(
            profile,
            starter_prior_means(),
            40.0,
            {"traffic_rate": 0.34, "damage_rate": 0.39},
        )

        self.assertLessEqual(projection.exit_before_4, projection.exit_before_5)
        self.assertLessEqual(projection.exit_before_5, projection.exit_before_6)

    def test_live_starter_rejects_nonmonotonic_exit_counts(self):
        profile = starter_profile()
        profile.update(
            {
                "exit_opportunities": 3,
                "exit_before_4": 2,
                "exit_before_5": 1,
                "exit_before_6": 3,
            }
        )

        with self.assertRaisesRegex(StarterProjectionError, "exit counts"):
            project_live_starter(
                profile,
                starter_prior_means(),
                40.0,
                {"traffic_rate": 0.34, "damage_rate": 0.39},
            )

    def test_live_starter_rejects_more_than_27_outs_per_appearance(self):
        profile = starter_profile()
        profile.update(
            {
                "appearances": 1,
                "outs": 28,
                "batters_faced": 30,
                "hits": 5,
                "walks_hbp": 2,
                "home_runs": 1,
                "strikeouts": 5,
                "runs": 2,
            }
        )

        with self.assertRaisesRegex(StarterProjectionError, "profile.outs"):
            project_live_starter(
                profile,
                starter_prior_means(),
                40.0,
                {"traffic_rate": 0.34, "damage_rate": 0.39},
            )

    def test_live_starter_rejects_prior_outs_mean_above_27(self):
        priors = starter_prior_means()
        priors.update({"outs": 28.0, "batters_faced": 30.0})

        with self.assertRaisesRegex(StarterProjectionError, "prior_means.outs"):
            project_live_starter(
                starter_profile(),
                priors,
                40.0,
                {"traffic_rate": 0.34, "damage_rate": 0.39},
            )

    def test_live_starter_accepts_exact_27_out_boundary(self):
        profile = starter_profile()
        profile.update(
            {
                "appearances": 1,
                "outs": 27,
                "batters_faced": 30,
                "hits": 5,
                "walks_hbp": 2,
                "home_runs": 1,
                "strikeouts": 5,
                "runs": 2,
            }
        )

        projection = project_live_starter(
            profile,
            starter_prior_means(),
            40.0,
            {"traffic_rate": 0.34, "damage_rate": 0.39},
        )

        self.assertAlmostEqual(projection.expected_outs, (27 + 40 * 15) / 41)

    def test_live_starter_materializes_hostile_get_mappings(self):
        projection = project_live_starter(
            _HostileGetMapping(starter_profile()),
            _HostileGetMapping(starter_prior_means()),
            40.0,
            _HostileGetMapping(
                {"traffic_rate": 0.34, "damage_rate": 0.39}
            ),
        )

        self.assertTrue(math.isfinite(projection.expected_outs))

    def test_live_starter_mapping_failures_use_domain_error(self):
        with self.assertRaisesRegex(StarterProjectionError, "materialize"):
            project_live_starter(
                _BrokenMapping(),
                starter_prior_means(),
                40.0,
                {"traffic_rate": 0.34, "damage_rate": 0.39},
            )

    def test_live_starter_rejects_cycles_and_excessive_depth(self):
        cyclic = {}
        cyclic["self"] = cyclic
        deep = {"leaf": True}
        for _index in range(70):
            deep = {"nested": deep}

        for label, profile, message in (
            ("cycle", cyclic, "cyclic live input structure"),
            ("depth", deep, "live input nesting depth exceeds 64"),
        ):
            with self.subTest(label=label):
                with self.assertRaisesRegex(StarterProjectionError, message):
                    project_live_starter(
                        profile,
                        starter_prior_means(),
                        40.0,
                        {"traffic_rate": 0.34, "damage_rate": 0.39},
                    )

    def test_trusted_live_starter_materializer_errors_remain_visible(self):
        for error_type in (
            TypeError,
            ValueError,
            ArithmeticError,
            KeyError,
            AssertionError,
            RuntimeError,
        ):
            with self.subTest(error_type=error_type.__name__):
                message = f"trusted starter {error_type.__name__}"
                with patch(
                    "analysis_tools.model_v2.starter._materialize_live_value",
                    side_effect=error_type(message),
                ):
                    with self.assertRaises(error_type) as captured:
                        project_live_starter(
                            starter_profile(),
                            starter_prior_means(),
                            40.0,
                            {"traffic_rate": 0.34, "damage_rate": 0.39},
                        )
                self.assertIs(type(captured.exception), error_type)
                self.assertEqual(captured.exception.args, (message,))

    def test_live_starter_huge_appearance_count_uses_domain_error(self):
        profile = starter_profile()
        profile["appearances"] = 10**1000

        with self.assertRaises(StarterProjectionError):
            project_live_starter(
                profile,
                starter_prior_means(),
                40.0,
                {"traffic_rate": 0.34, "damage_rate": 0.39},
            )

    def test_short_sample_stays_near_role_prior_and_has_wider_uncertainty(self):
        stable = project_starter(self.model, "stable-sp")
        short = project_starter(self.model, "short-sp")

        self.assertEqual(short.role, "unknown_starter")
        self.assertGreater(short.uncertainty, stable.uncertainty)
        prior = self.model.role_priors["unknown_starter"]["expected_outs"]
        self.assertLess(abs(short.expected_outs - prior), 3.0)
        self.assertGreater(short.pitch_mix_uncertainty, stable.pitch_mix_uncertainty)
        self.assertEqual(short.pitch_mix_adjustment, 0.0)

    def test_lineup_damage_changes_runs_without_changing_starter_identity_or_role(self):
        ordinary = project_starter(
            self.model,
            "stable-sp",
            opponent={"traffic_rate": 0.31, "damage_rate": 0.32},
        )
        damaging = project_starter(
            self.model,
            "stable-sp",
            opponent={"traffic_rate": 0.31, "damage_rate": 0.58},
        )

        self.assertEqual(ordinary.starter_id, damaging.starter_id)
        self.assertEqual(ordinary.role, damaging.role)
        self.assertGreater(damaging.expected_runs, ordinary.expected_runs)

    def test_tiny_opponent_history_cannot_outweigh_current_component_form(self):
        current_form = project_starter(
            self.model,
            "stable-sp",
            opponent={
                "traffic_rate": 0.31,
                "damage_rate": 0.32,
                "history_damage_rate": 0.95,
                "history_opportunities": 3,
            },
        )
        established_form = project_starter(
            self.model,
            "stable-sp",
            opponent={
                "traffic_rate": 0.31,
                "damage_rate": 0.48,
                "history_damage_rate": 0.40,
                "history_opportunities": 200,
            },
        )

        self.assertLess(current_form.expected_runs, established_form.expected_runs)

    def test_collapse_paths_are_named_and_mutually_exclusive(self):
        projection = project_starter(
            self.model,
            "collapse-sp",
            opponent={"traffic_rate": 0.46, "damage_rate": 0.56},
        )

        self.assertEqual(set(projection.collapse_paths), set(COLLAPSE_PATHS))
        self.assertTrue(all(0.0 <= value <= 1.0 for value in projection.collapse_paths.values()))
        mutually_exclusive = ("hit_heavy", "walk_heavy", "hr_heavy", "mixed_collapse")
        self.assertAlmostEqual(
            sum(projection.collapse_paths[name] for name in mutually_exclusive),
            projection.collapse_probability,
        )
        self.assertLessEqual(projection.collapse_probability, 1.0)
        self.assertTrue(0.0 <= projection.command_suppression <= 1.0)
        self.assertTrue(0.0 <= projection.traffic_survivor <= 1.0)

    def test_command_suppression_does_not_erase_independent_hr_collapse(self):
        common = {
            "expected_runs": 2.6,
            "expected_outs": 16.0,
            "expected_bf": 23.0,
            "expected_hits": 5.0,
            "expected_walks_hbp": 1.4,
            "expected_strikeouts": 6.5,
            "opponent": {"traffic_rate": 0.31, "damage_rate": 0.36},
            "component_hit_rate": 0.22,
            "component_walk_rate": 0.06,
            "component_k_rate": 0.28,
        }
        low_hr = _collapse_paths(
            **common,
            expected_home_runs=0.3,
            component_hr_rate=0.012,
        )
        high_hr = _collapse_paths(
            **common,
            expected_home_runs=1.8,
            component_hr_rate=0.075,
        )

        self.assertAlmostEqual(low_hr[2], high_hr[2])
        self.assertGreater(high_hr[0]["hr_heavy"], low_hr[0]["hr_heavy"])

    def test_better_command_produces_more_command_suppression(self):
        common = {
            "expected_runs": 2.6,
            "expected_outs": 16.0,
            "expected_bf": 23.0,
            "expected_hits": 5.0,
            "expected_home_runs": 0.6,
            "opponent": {"traffic_rate": 0.31, "damage_rate": 0.36},
            "component_hit_rate": 0.22,
            "component_hr_rate": 0.025,
        }
        good_command = _collapse_paths(
            **common,
            expected_walks_hbp=1.0,
            expected_strikeouts=7.5,
            component_walk_rate=0.04,
            component_k_rate=0.33,
        )
        poor_command = _collapse_paths(
            **common,
            expected_walks_hbp=3.2,
            expected_strikeouts=3.5,
            component_walk_rate=0.14,
            component_k_rate=0.15,
        )

        self.assertGreater(good_command[2], poor_command[2])

    def test_model_artifact_retains_coefficients_role_priors_and_uncertainty(self):
        artifact = self.model.to_dict()

        self.assertIn("coefficients", artifact)
        self.assertIn("role_priors", artifact)
        self.assertIn("uncertainty", artifact)
        for role in ("established_starter", "swingman", "opener", "unknown_starter"):
            self.assertIn(role, artifact["role_priors"])


if __name__ == "__main__":
    unittest.main()
