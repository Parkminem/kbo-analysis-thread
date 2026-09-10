import copy
import hashlib
import json
import math
from pathlib import Path
import unittest
from unittest.mock import patch
from collections.abc import Mapping

import analysis_tools.model_v2.handoff_residual as handoff_module
import analysis_tools.model_v2.simulation as simulation_module
from analysis_tools.model_v2.calibration_acceptance import _handoff_predictions
from analysis_tools.model_v2.simulation import (
    baseball_input_hash,
    simulate_game,
    simulate_game_evaluation_trace,
)


FIXTURE = Path(__file__).parents[1] / "fixtures" / "model_v2" / "simulation_input.json"


def fixture():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def calibrated_fixture(share):
    payload = fixture()
    baseball = payload["baseball_input"]
    for side in ("home", "away"):
        offense = baseball[f"{side}_offense"]
        offense["full_lineup_expected_runs"] = 4.0
        offense["conversion_mean"] = 0.40
        _refresh_offense_lineage(offense, baseball[f"{side}_team"])
    baseball["first_five_calibration"] = {
        "schema_version": "first-five-calibration-runtime.v1",
        "status": "calibrated",
        "artifact_sha256": "sha256:" + "a" * 64,
        "effective_share": {"home": share, "away": share},
        "calibration_confidence": 0.8,
        "bootstrap_standard_error": 0.01,
        "source_quality_reason": None,
    }
    return payload


def _refresh_offense_lineage(offense, team_id):
    lineage = {
        "schema_version": "compiled-offense-lineage.v1",
        "team_id": team_id,
        "sources": [
            {
                "source_id": "fixture-baseball-evidence",
                "sha256": "sha256:" + "b" * 64,
            }
        ],
        "fitted_artifact_hash": "sha256:" + "c" * 64,
    }
    material = {
        **lineage,
        "offense_evidence": {
            name: offense[name]
            for name in (
                "full_lineup_expected_runs",
                "traffic_mean",
                "damage_mean",
                "conversion_mean",
            )
        },
    }
    lineage["digest"] = "sha256:" + hashlib.sha256(
        json.dumps(
            material,
            ensure_ascii=True,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    offense["full_lineup_expected_runs_lineage"] = lineage


class _MutatingMapping(Mapping):
    def __init__(self, value):
        self.value = value

    def __getitem__(self, key):
        return self.value[key]

    def __iter__(self):
        return iter(self.value)

    def __len__(self):
        return len(self.value)

    def get(self, key, default=None):
        value = self.value.get(key, default)
        if key == "baseball_input":
            self.value["baseball_input"]["home_offense"][
                "first_five_runs"
            ] = 99.0
        return value


def simulate_with_first_five_trace(payload):
    trace = []
    first_five_score = simulation_module._first_five_score

    def capture(
        offense_side,
        pitching_side,
        starter_outs,
        context,
        first_five_share,
        rng,
        risk_rng,
        handoff_rng,
    ):
        score = first_five_score(
            offense_side,
            pitching_side,
            starter_outs,
            context,
            first_five_share,
            rng,
            risk_rng,
            handoff_rng,
        )
        trace.append(
            (
                offense_side.team_id,
                starter_outs,
                rng.material,
                risk_rng.material,
                handoff_rng.material,
                score,
            )
        )
        return score

    with patch.object(
        simulation_module,
        "_first_five_score",
        side_effect=capture,
    ):
        result = simulate_game(payload)
    return result, tuple(trace)


def simulate_with_component_trace(payload):
    trace = {"duration": [], "first": [], "late": []}
    duration = simulation_module._starter_duration
    first_five = simulation_module._first_five_score
    late = simulation_module._late_score

    def capture_duration(starter, context_uncertainty, rng):
        value = duration(starter, context_uncertainty, rng)
        trace["duration"].append((rng.material, value))
        return value

    def capture_first(
        offense_side,
        pitching_side,
        starter_outs,
        context,
        first_five_share,
        rng,
        risk_rng,
        handoff_rng,
    ):
        value = first_five(
            offense_side,
            pitching_side,
            starter_outs,
            context,
            first_five_share,
            rng,
            risk_rng,
            handoff_rng,
        )
        trace["first"].append(
            (rng.material, risk_rng.material, handoff_rng.material, value)
        )
        return value

    def capture_late(offense_side, pitching_side, starter_outs, context, rng):
        value = late(offense_side, pitching_side, starter_outs, context, rng)
        trace["late"].append((rng.material, value))
        return value

    with (
        patch.object(simulation_module, "_starter_duration", side_effect=capture_duration),
        patch.object(simulation_module, "_first_five_score", side_effect=capture_first),
        patch.object(simulation_module, "_late_score", side_effect=capture_late),
    ):
        result = simulate_game(payload)
    return result, trace


def simulate_with_team_component_trace(payload):
    trace = {"first": {}, "late": {}}
    first_five = simulation_module._first_five_score
    late = simulation_module._late_score

    def capture_first(
        offense_side,
        pitching_side,
        starter_outs,
        context,
        first_five_share,
        rng,
        risk_rng,
        handoff_rng,
    ):
        trace["first"].setdefault(offense_side.team_id, []).append(
            (rng.material, risk_rng.material, handoff_rng.material)
        )
        return first_five(
            offense_side,
            pitching_side,
            starter_outs,
            context,
            first_five_share,
            rng,
            risk_rng,
            handoff_rng,
        )

    def capture_late(offense_side, pitching_side, starter_outs, context, rng):
        trace["late"].setdefault(offense_side.team_id, []).append(rng.material)
        return late(offense_side, pitching_side, starter_outs, context, rng)

    with (
        patch.object(
            simulation_module,
            "_first_five_score",
            side_effect=capture_first,
        ),
        patch.object(simulation_module, "_late_score", side_effect=capture_late),
    ):
        result = simulate_game(payload)
    return result, trace


class SimulationReproducibilityTest(unittest.TestCase):
    def test_handoff_bridge_uses_exact_centered_contract(self):
        offense = simulation_module._SideInputs(
            "HOME", {}, {"first_five_runs": 0.0, "uncertainty": 0.0}, {}
        )
        pitching = simulation_module._SideInputs(
            "AWAY",
            {
                "pitcher_only_traffic_ratio": 1.0,
                "pitcher_only_damage_ratio": 1.0,
                "collapse_probability": 0.0,
                "uncertainty": 0.0,
            },
            {},
            {
                "bridge_runs": 1.0,
                "uncertainty": 0.1,
                "handoff_cluster": {
                    "residual_mean_delta_runs": 0.2,
                    "residual_sigma_delta": 0.1,
                    "residual_upper_tail_probability": 0.4,
                    "residual_cluster_increment_runs": 1.5,
                },
            },
        )
        context = {
            "traffic_multiplier": 1.0,
            "damage_multiplier": 1.0,
            "uncertainty": 0.0,
        }
        rng = simulation_module._StableRandom("handoff-base")
        handoff_rng = simulation_module._StableRandom("handoff-cluster")
        calls = []

        def identity(mean, sigma, _rng):
            calls.append((mean, sigma, _rng.material))
            return mean

        with (
            patch.object(simulation_module, "_mean_preserving_lognormal", side_effect=identity),
            patch.object(rng, "poisson", side_effect=lambda mean: mean),
            patch.object(handoff_rng, "uniform", return_value=0.1),
        ):
            score = simulation_module._first_five_score(
                offense,
                pitching,
                12.0,
                context,
                5.0 / 9.0,
                rng,
                simulation_module._StableRandom("handoff-risk"),
                handoff_rng,
            )

        exposure = 0.5
        bridge_mean = (1.0 + 0.2) * exposure
        probability = 0.4 * exposure
        increment = 1.5 * exposure
        noncluster_mean = bridge_mean - probability * increment
        self.assertAlmostEqual(calls[1][0], noncluster_mean)
        self.assertAlmostEqual(
            calls[1][1], math.tanh(0.1) + 0.1 * exposure
        )
        self.assertAlmostEqual(score, noncluster_mean + increment)

    def test_handoff_rejects_negative_noncluster_mean_before_random_draws(self):
        offense = simulation_module._SideInputs(
            "HOME", {}, {"first_five_runs": 0.0}, {}
        )
        pitching = simulation_module._SideInputs(
            "AWAY",
            {"collapse_probability": 0.0},
            {},
            {
                "bridge_runs": 0.0,
                "uncertainty": 0.0,
                "handoff_cluster": {
                    "residual_mean_delta_runs": 0.0,
                    "residual_sigma_delta": 0.0,
                    "residual_upper_tail_probability": 1.0,
                    "residual_cluster_increment_runs": 1.0,
                },
            },
        )
        with patch.object(
            simulation_module._StableRandom,
            "uniform",
            side_effect=AssertionError("RNG must not run"),
        ):
            with self.assertRaisesRegex(ValueError, "noncluster_mean"):
                simulation_module._first_five_score(
                    offense,
                    pitching,
                    12.0,
                    {"traffic_multiplier": 1.0, "damage_multiplier": 1.0, "uncertainty": 0.0},
                    5.0 / 9.0,
                    simulation_module._StableRandom("negative-base"),
                    simulation_module._StableRandom("negative-risk"),
                    simulation_module._StableRandom("negative-handoff"),
                )

    def test_simulation_rejects_invalid_handoff_centering_before_duration_rng(self):
        payload = fixture()
        baseball = payload["baseball_input"]
        baseball["home_starter"]["expected_outs"] = 27.0
        baseball["away_starter"]["expected_outs"] = 27.0
        baseball["bullpen"]["home"].update(
            {
                "bridge_runs": 0.0,
                "handoff_cluster": {
                    "residual_mean_delta_runs": 0.0,
                    "residual_sigma_delta": 0.0,
                    "residual_upper_tail_probability": 1.0,
                    "residual_cluster_increment_runs": 1.0,
                },
            }
        )

        with patch.object(
            simulation_module._StableRandom,
            "__init__",
            side_effect=AssertionError("RNG must not be constructed"),
        ):
            with self.assertRaisesRegex(ValueError, "noncluster_mean"):
                simulate_game(payload)

    def test_handoff_accepts_maximum_sigma_delta_at_maximum_early_exposure(self):
        offense = simulation_module._SideInputs(
            "HOME", {}, {"first_five_runs": 0.0, "uncertainty": 0.0}, {}
        )
        pitching = simulation_module._SideInputs(
            "AWAY",
            {
                "pitcher_only_traffic_ratio": 1.0,
                "pitcher_only_damage_ratio": 1.0,
                "collapse_probability": 0.0,
                "uncertainty": 0.0,
            },
            {},
            {
                "bridge_runs": 1.0,
                "uncertainty": 0.1,
                "handoff_cluster": {
                    "residual_mean_delta_runs": 0.0,
                    "residual_sigma_delta": 0.11,
                    "residual_upper_tail_probability": 0.0,
                    "residual_cluster_increment_runs": 0.0,
                },
            },
        )

        score = simulation_module._first_five_score(
            offense,
            pitching,
            6.0,
            {
                "traffic_multiplier": 1.0,
                "damage_multiplier": 1.0,
                "uncertainty": 0.0,
            },
            5.0 / 9.0,
            simulation_module._StableRandom("max-handoff-base"),
            simulation_module._StableRandom("max-handoff-risk"),
            simulation_module._StableRandom("max-handoff-cluster"),
        )

        self.assertIsInstance(score, int)

    def test_handoff_rejects_sigma_delta_above_contract(self):
        bullpen = {
            "handoff_cluster": {
                "residual_mean_delta_runs": 0.0,
                "residual_sigma_delta": 0.110001,
                "residual_upper_tail_probability": 0.0,
                "residual_cluster_increment_runs": 0.0,
            }
        }

        with self.assertRaisesRegex(ValueError, "handoff.residual_sigma_delta"):
            simulation_module._handoff_contract(bullpen)

    def test_handoff_simulator_uses_shared_runtime_parameter_limits(self):
        expected_limits = {
            "residual_mean_delta_runs": (-30.0, 30.0),
            "residual_sigma_delta": (0.0, 0.11),
            "residual_upper_tail_probability": (0.0, 1.0),
            "residual_cluster_increment_runs": (0.0, 30.0),
        }
        limits = getattr(handoff_module, "HANDOFF_RUNTIME_PARAMETER_LIMITS", {})
        self.assertEqual(dict(limits), expected_limits)

        maximum = {name: bounds[1] for name, bounds in expected_limits.items()}
        accepted = simulation_module._handoff_contract(
            {"handoff_cluster": maximum}
        )
        self.assertEqual(accepted, maximum)
        terms = simulation_module._handoff_runtime_terms(
            {"bridge_runs": 0.0, "handoff_cluster": maximum},
            1.5,
            0.0,
        )
        self.assertEqual(terms["noncluster_mean"], 0.0)

        for name, bounds in expected_limits.items():
            with self.subTest(name=name):
                invalid = dict(maximum)
                invalid[name] = bounds[1] + 0.000001
                with self.assertRaises(ValueError):
                    simulation_module._handoff_contract(
                        {"handoff_cluster": invalid}
                    )

    def test_handoff_sigma_cap_covers_stable_normal_support_without_clamp(self):
        sigma_delta = handoff_module.HANDOFF_RUNTIME_PARAMETER_LIMITS[
            "residual_sigma_delta"
        ][1]
        terms = simulation_module._handoff_runtime_terms(
            {
                "bridge_runs": 30.0,
                "handoff_cluster": {
                    "residual_mean_delta_runs": 30.0,
                    "residual_sigma_delta": sigma_delta,
                    "residual_upper_tail_probability": 0.0,
                    "residual_cluster_increment_runs": 0.0,
                },
            },
            1.5,
            1.0,
        )
        self.assertEqual(terms["noncluster_mean"], 90.0)
        total_sigma = 1.0 + 1.5 * sigma_delta
        self.assertEqual(terms["bridge_sigma"], total_sigma)

        uniform_floor = 2.0**-53
        z_abs_max = math.sqrt(-2.0 * math.log(uniform_floor))
        safe_total_sigma = z_abs_max - math.sqrt(
            z_abs_max**2 - 2.0 * math.log(1_000_000.0 / 90.0)
        )
        self.assertLessEqual(total_sigma, safe_total_sigma)

        rng = simulation_module._StableRandom("maximum-normal-support")
        with patch.object(rng, "uniform", side_effect=(uniform_floor, uniform_floor)):
            supported_z = rng.normal()
        self.assertLessEqual(abs(supported_z), z_abs_max)

        expected = 90.0 * math.exp(
            -0.5 * total_sigma * total_sigma + total_sigma * supported_z
        )
        draw_rng = simulation_module._StableRandom("maximum-handoff-draw")
        with patch.object(draw_rng, "normal", return_value=supported_z):
            actual = simulation_module._mean_preserving_lognormal(
                90.0, total_sigma, draw_rng
            )
        self.assertEqual(actual, expected)
        self.assertLess(actual, 1_000_000.0)

    def test_handoff_sigma_z_4_5005_regression_preserves_equation(self):
        sigma_delta = handoff_module.HANDOFF_RUNTIME_PARAMETER_LIMITS[
            "residual_sigma_delta"
        ][1]
        total_sigma = 1.0 + 1.5 * sigma_delta
        z_value = 4.5005
        expected = 90.0 * math.exp(
            -0.5 * total_sigma * total_sigma + total_sigma * z_value
        )
        rng = simulation_module._StableRandom("reviewer-regression")

        with patch.object(rng, "normal", return_value=z_value):
            actual = simulation_module._mean_preserving_lognormal(
                90.0, total_sigma, rng
            )

        self.assertEqual(actual, expected)
        self.assertLess(actual, 1_000_000.0)

    def test_handoff_numeric_overflow_is_closed_as_value_error(self):
        bullpen = {
            "handoff_cluster": {
                "residual_mean_delta_runs": 10**10_000,
                "residual_sigma_delta": 0.0,
                "residual_upper_tail_probability": 0.0,
                "residual_cluster_increment_runs": 0.0,
            }
        }

        with self.assertRaises(ValueError):
            simulation_module._handoff_contract(bullpen)

    def test_handoff_is_exactly_inactive_at_fifteen_outs(self):
        offense = simulation_module._SideInputs(
            "HOME", {}, {"first_five_runs": 2.0, "uncertainty": 0.0}, {}
        )
        starter = {
            "pitcher_only_traffic_ratio": 1.0,
            "pitcher_only_damage_ratio": 1.0,
            "collapse_probability": 0.0,
            "uncertainty": 0.0,
        }
        baseline = simulation_module._SideInputs(
            "AWAY", starter, {}, {"bridge_runs": 1.0, "uncertainty": 0.1}
        )
        changed = simulation_module._SideInputs(
            "AWAY",
            starter,
            {},
            {
                "bridge_runs": 1.0,
                "uncertainty": 0.1,
                "handoff_cluster": {
                    "residual_mean_delta_runs": 1.0,
                    "residual_sigma_delta": 0.11,
                    "residual_upper_tail_probability": 1.0,
                    "residual_cluster_increment_runs": 3.0,
                },
            },
        )
        context = {
            "traffic_multiplier": 1.0,
            "damage_multiplier": 1.0,
            "uncertainty": 0.0,
        }

        first = simulation_module._first_five_score(
            offense,
            baseline,
            15.0,
            context,
            5.0 / 9.0,
            simulation_module._StableRandom("inactive-base"),
            simulation_module._StableRandom("inactive-risk"),
            simulation_module._StableRandom("inactive-handoff-a"),
        )
        second = simulation_module._first_five_score(
            offense,
            changed,
            15.0,
            context,
            5.0 / 9.0,
            simulation_module._StableRandom("inactive-base"),
            simulation_module._StableRandom("inactive-risk"),
            simulation_module._StableRandom("inactive-handoff-b"),
        )
        self.assertEqual(first, second)

    def test_handoff_change_preserves_every_late_draw_byte(self):
        baseline = fixture()
        changed = copy.deepcopy(baseline)
        changed["baseball_input"]["bullpen"]["away"]["handoff_cluster"] = {
            "residual_mean_delta_runs": 0.1,
            "residual_sigma_delta": 0.1,
            "residual_upper_tail_probability": 0.2,
            "residual_cluster_increment_runs": 0.5,
        }

        first, first_trace = simulate_with_component_trace(baseline)
        second, second_trace = simulate_with_component_trace(changed)
        self.assertEqual(first_trace["duration"], second_trace["duration"])
        self.assertEqual(first_trace["late"], second_trace["late"])
        self.assertNotEqual(first["first_five"], second["first_five"])
        self.assertNotEqual(first["full_game"], second["full_game"])

    def test_evaluation_trace_exports_exact_empirical_bridge_distribution(self):
        baseline = fixture()
        changed = copy.deepcopy(baseline)
        changed["baseball_input"]["bullpen"]["away"]["handoff_cluster"] = {
            "residual_mean_delta_runs": 0.1,
            "residual_sigma_delta": 0.1,
            "residual_upper_tail_probability": 0.2,
            "residual_cluster_increment_runs": 0.5,
        }

        traced = simulate_game_evaluation_trace(baseline).to_dict()
        changed_trace = simulate_game_evaluation_trace(changed).to_dict()
        ordinary = simulate_game(baseline).to_dict()
        evaluation = traced.pop("evaluation_trace")

        self.assertEqual(traced, ordinary)
        for side in ("home", "away"):
            bridge = evaluation["bridge"][side]
            draws = bridge["draws"]
            self.assertEqual(bridge["draw_count"], len(draws))
            self.assertAlmostEqual(bridge["mean"], sum(draws) / len(draws))
            self.assertEqual(
                bridge["draws_sha256"],
                "sha256:" + hashlib.sha256(
                    json.dumps(
                        draws, sort_keys=True, separators=(",", ":")
                    ).encode("utf-8")
                ).hexdigest(),
            )
        self.assertEqual(
            evaluation["late_draws_sha256"],
            changed_trace["evaluation_trace"]["late_draws_sha256"],
        )
        self.assertNotEqual(
            evaluation["bridge"]["away"]["draws_sha256"],
            changed_trace["evaluation_trace"]["bridge"]["away"]["draws_sha256"],
        )

        replay_handoff = _handoff_predictions(
            baseline["baseball_input"], evaluation
        )
        by_team = {row["team_id"]: row for row in replay_handoff}
        for side in ("home", "away"):
            team_id = baseline["baseball_input"][f"{side}_team"]
            self.assertEqual(
                by_team[team_id]["bridge_mean"],
                evaluation["bridge"][side]["mean"],
            )
            self.assertEqual(
                by_team[team_id]["bridge_q90"],
                evaluation["bridge"][side]["q90"],
            )

    def test_evaluation_trace_is_collected_in_one_simulation_pass(self):
        payload = fixture()
        draws = payload["config"]["draws"]
        scorer = simulation_module._first_five_score_with_trace

        with patch.object(
            simulation_module,
            "_first_five_score_with_trace",
            wraps=scorer,
        ) as traced_score:
            simulate_game_evaluation_trace(payload)

        self.assertEqual(traced_score.call_count, draws * 2)

    def test_handoff_cluster_preserves_the_declared_bridge_mean(self):
        offense = simulation_module._SideInputs(
            "HOME", {}, {"first_five_runs": 0.0, "uncertainty": 0.0}, {}
        )
        starter = {
            "pitcher_only_traffic_ratio": 1.0,
            "pitcher_only_damage_ratio": 1.0,
            "collapse_probability": 0.0,
            "uncertainty": 0.0,
        }
        context = {
            "traffic_multiplier": 1.0,
            "damage_multiplier": 1.0,
            "uncertainty": 0.0,
        }
        neutral = simulation_module._SideInputs(
            "AWAY", starter, {}, {"bridge_runs": 1.0, "uncertainty": 0.0}
        )
        clustered = simulation_module._SideInputs(
            "AWAY",
            starter,
            {},
            {
                "bridge_runs": 1.0,
                "uncertainty": 0.0,
                "handoff_cluster": {
                    "residual_mean_delta_runs": 0.0,
                    "residual_sigma_delta": 0.0,
                    "residual_upper_tail_probability": 0.2,
                    "residual_cluster_increment_runs": 0.5,
                },
            },
        )

        def draw(pitching, index):
            rng = simulation_module._StableRandom(f"mean-base:{index}")
            with patch.object(rng, "poisson", side_effect=lambda mean: mean):
                return simulation_module._first_five_score(
                    offense,
                    pitching,
                    12.0,
                    context,
                    5.0 / 9.0,
                    rng,
                    simulation_module._StableRandom(f"mean-risk:{index}"),
                    simulation_module._StableRandom(f"mean-handoff:{index}"),
                )

        neutral_mean = sum(draw(neutral, index) for index in range(5_000)) / 5_000
        clustered_mean = sum(draw(clustered, index) for index in range(5_000)) / 5_000
        self.assertAlmostEqual(neutral_mean, 0.5, delta=0.02)
        self.assertAlmostEqual(clustered_mean, neutral_mean, delta=0.02)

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
    def test_calibrated_share_controls_first_five_mean(self):
        low = simulate_game(calibrated_fixture(0.2))
        high = simulate_game(calibrated_fixture(0.8))

        self.assertGreater(
            high["first_five"]["total"]["mean"],
            2.0 * low["first_five"]["total"]["mean"],
        )

    def test_calibrated_runtime_requires_source_backed_full_lineup_runs(self):
        cases = {}
        missing = calibrated_fixture(0.5)
        missing["baseball_input"]["home_offense"].pop(
            "full_lineup_expected_runs"
        )
        cases["missing"] = (
            missing,
            "calibrated first-five home offense input is invalid",
        )
        negative = calibrated_fixture(0.5)
        negative["baseball_input"]["home_offense"][
            "full_lineup_expected_runs"
        ] = -0.1
        cases["negative"] = (
            negative,
            "home_offense.full_lineup_expected_runs",
        )
        nonfinite = calibrated_fixture(0.5)
        nonfinite["baseball_input"]["home_offense"][
            "full_lineup_expected_runs"
        ] = math.nan
        cases["nonfinite"] = (nonfinite, "simulation snapshot")
        malformed = calibrated_fixture(0.5)
        malformed["baseball_input"]["home_offense"][
            "full_lineup_expected_runs"
        ] = "4.0"
        cases["malformed"] = (
            malformed,
            "home_offense.full_lineup_expected_runs",
        )
        unbacked = calibrated_fixture(0.5)
        unbacked["baseball_input"]["home_offense"].pop(
            "full_lineup_expected_runs_lineage"
        )
        cases["unbacked"] = (
            unbacked,
            "calibrated first-five home offense input is invalid",
        )

        for name, (payload, message) in cases.items():
            with self.subTest(name=name):
                with self.assertRaisesRegex(
                    ValueError,
                    message,
                ):
                    simulate_game(payload)

    def test_forged_expected_runs_with_stale_lineage_digest_is_rejected(self):
        payload = calibrated_fixture(0.5)
        payload["baseball_input"]["home_offense"][
            "full_lineup_expected_runs"
        ] = 12.0

        with self.assertRaisesRegex(
            ValueError,
            "calibrated first-five home offense lineage mismatch",
        ):
            simulate_game(payload)

    def test_mutating_mapping_cannot_diverge_hash_from_used_snapshot(self):
        payload = _MutatingMapping(fixture())

        with self.assertRaisesRegex(
            ValueError,
            "simulation snapshot requires plain dictionaries",
        ):
            simulate_game(payload)

    def test_snapshot_rejects_nonfinite_and_unsupported_values(self):
        nonfinite = fixture()
        nonfinite["baseball_input"]["context"]["uncertainty"] = math.nan
        unsupported = fixture()
        unsupported["baseball_input"]["unsupported"] = {"not-json"}

        for name, payload in (("nonfinite", nonfinite), ("unsupported", unsupported)):
            with self.subTest(name=name):
                with self.assertRaisesRegex(
                    ValueError,
                    "simulation snapshot",
                ):
                    simulate_game(payload)

    def test_numeric_contract_rejects_extreme_and_negative_multipliers_before_rng(self):
        huge_runs = calibrated_fixture(0.5)
        huge_runs["baseball_input"]["home_offense"][
            "full_lineup_expected_runs"
        ] = 1e308
        _refresh_offense_lineage(
            huge_runs["baseball_input"]["home_offense"],
            huge_runs["baseball_input"]["home_team"],
        )
        negative_context = fixture()
        negative_context["baseball_input"]["context"][
            "traffic_multiplier"
        ] = -1.0
        huge_ratio = fixture()
        huge_ratio["baseball_input"]["away_starter"][
            "pitcher_only_damage_ratio"
        ] = 1e308

        cases = (
            ("runs", huge_runs, "home_offense.full_lineup_expected_runs"),
            ("context", negative_context, "context.traffic_multiplier"),
            ("starter", huge_ratio, "away_starter.pitcher_only_damage_ratio"),
        )
        for name, payload, message in cases:
            with self.subTest(name=name):
                with patch.object(
                    simulation_module._StableRandom,
                    "uniform",
                    side_effect=AssertionError("RNG must not run"),
                ):
                    with self.assertRaisesRegex(ValueError, message):
                        simulate_game(payload)

    def test_final_random_rates_reject_nonfinite_or_unbounded_values(self):
        rng = simulation_module._StableRandom("unsafe-rate")

        with self.assertRaisesRegex(ValueError, "simulation rate"):
            rng.poisson(math.inf)
        with patch.object(rng, "normal", return_value=1e308):
            with self.assertRaisesRegex(ValueError, "lognormal rate"):
                simulation_module._mean_preserving_lognormal(1.0, 1.0, rng)

    def test_missing_calibration_exposes_exact_legacy_runtime(self):
        result = simulate_game(fixture())

        self.assertEqual(
            result["first_five_calibration"],
            {
                "schema_version": "first-five-calibration-runtime.v1",
                "status": "legacy_uncalibrated",
                "artifact_sha256": None,
                "effective_share": 5.0 / 9.0,
                "source_quality_reason": (
                    "first_five_calibration_artifact_unavailable"
                ),
            },
        )

    def test_first_five_mean_applies_each_owned_factor_once(self):
        offense = simulation_module._SideInputs(
            "HOME",
            {},
            {
                "full_lineup_expected_runs": 4.0,
                "traffic_mean": 0.90,
                "damage_mean": 0.90,
                "uncertainty": 0.0,
            },
            {},
        )
        pitching = simulation_module._SideInputs(
            "AWAY",
            {
                "pitcher_only_traffic_ratio": 1.20,
                "pitcher_only_damage_ratio": 0.80,
                "collapse_probability": 0.0,
                "uncertainty": 0.0,
            },
            {},
            {"bridge_runs": 0.0, "uncertainty": 0.0},
        )
        context = {
            "traffic_multiplier": 1.10,
            "damage_multiplier": 0.90,
            "uncertainty": 0.0,
        }
        rng = simulation_module._StableRandom("owned-mean")
        expected = 4.0 * 0.50 * 1.10 * 0.90 * 1.09 * 1.20 * 0.80

        with (
            patch.object(
                simulation_module,
                "_mean_preserving_lognormal",
                side_effect=lambda mean, _sigma, _rng: mean,
            ),
            patch.object(
                simulation_module,
                "_mean_preserving_collapse_multiplier",
                return_value=1.0,
            ),
            patch.object(rng, "poisson", side_effect=lambda mean: mean),
        ):
            actual = simulation_module._first_five_score(
                offense,
                pitching,
                12.0,
                context,
                0.50,
                rng,
                simulation_module._StableRandom("owned-risk"),
                simulation_module._StableRandom("owned-handoff"),
            )

        self.assertAlmostEqual(actual, expected)

    def test_component_streams_follow_their_canonical_allowlists(self):
        baseline = fixture()
        calibration = calibrated_fixture(0.51)
        calibration["baseball_input"]["first_five_calibration"] = {
            "schema_version": "first-five-calibration-runtime.v1",
            "status": "calibrated",
            "artifact_sha256": "sha256:" + "a" * 64,
            "effective_share": {"home": 0.51, "away": 0.52},
            "calibration_confidence": 0.8,
            "bootstrap_standard_error": 0.01,
            "source_quality_reason": None,
        }
        handoff = copy.deepcopy(calibration)
        handoff["baseball_input"]["handoff"] = {
            "home": {"residual_mean": 0.20},
            "away": {"residual_mean": -0.10},
        }
        late_only = copy.deepcopy(calibration)
        late_only["baseball_input"]["bullpen"]["home"]["late_runs"] = 3.0
        late_only["baseball_input"]["bullpen"]["home"]["late_tail_sigma"] = 0.5

        _, base_trace = simulate_with_component_trace(baseline)
        _, calibration_trace = simulate_with_component_trace(calibration)
        _, handoff_trace = simulate_with_component_trace(handoff)
        _, late_trace = simulate_with_component_trace(late_only)

        self.assertEqual(base_trace["duration"], calibration_trace["duration"])
        self.assertEqual(calibration_trace["duration"], handoff_trace["duration"])
        self.assertEqual(calibration_trace["late"], handoff_trace["late"])
        self.assertEqual(
            [row[:3] for row in calibration_trace["first"]],
            [row[:3] for row in late_trace["first"]],
        )
        self.assertEqual(calibration_trace["duration"], late_trace["duration"])
        self.assertNotEqual(calibration_trace["late"], late_trace["late"])
        self.assertNotEqual(
            [row[2] for row in calibration_trace["first"]],
            [row[2] for row in handoff_trace["first"]],
        )

    def test_home_offense_change_preserves_away_first_five_random_bytes(self):
        baseline = calibrated_fixture(0.5)
        changed = copy.deepcopy(baseline)
        changed_home = changed["baseball_input"]["home_offense"]
        changed_home["full_lineup_expected_runs"] = 5.0
        _refresh_offense_lineage(
            changed_home,
            changed["baseball_input"]["home_team"],
        )

        _, baseline_trace = simulate_with_team_component_trace(baseline)
        _, changed_trace = simulate_with_team_component_trace(changed)
        home_team = baseline["baseball_input"]["home_team"]
        away_team = baseline["baseball_input"]["away_team"]

        self.assertEqual(
            baseline_trace["first"][away_team],
            changed_trace["first"][away_team],
        )
        self.assertNotEqual(
            baseline_trace["first"][home_team],
            changed_trace["first"][home_team],
        )

    def test_home_late_bullpen_change_only_reseeds_away_late_stream(self):
        baseline = fixture()
        changed = copy.deepcopy(baseline)
        changed["baseball_input"]["bullpen"]["home"]["late_runs"] = 3.0

        _, baseline_trace = simulate_with_team_component_trace(baseline)
        _, changed_trace = simulate_with_team_component_trace(changed)
        home_team = baseline["baseball_input"]["home_team"]
        away_team = baseline["baseball_input"]["away_team"]

        self.assertEqual(
            baseline_trace["late"][home_team],
            changed_trace["late"][home_team],
        )
        self.assertNotEqual(
            baseline_trace["late"][away_team],
            changed_trace["late"][away_team],
        )

    def test_team_swap_preserves_team_scoped_draws_and_swaps_outputs(self):
        baseline = calibrated_fixture(0.5)
        swapped = copy.deepcopy(baseline)
        baseball = swapped["baseball_input"]
        for left, right in (
            ("home_team", "away_team"),
            ("home_starter", "away_starter"),
            ("home_offense", "away_offense"),
        ):
            baseball[left], baseball[right] = baseball[right], baseball[left]
        baseball["bullpen"]["home"], baseball["bullpen"]["away"] = (
            baseball["bullpen"]["away"],
            baseball["bullpen"]["home"],
        )
        shares = baseball["first_five_calibration"]["effective_share"]
        shares["home"], shares["away"] = shares["away"], shares["home"]

        original_result, original_trace = simulate_with_team_component_trace(
            baseline
        )
        swapped_result, swapped_trace = simulate_with_team_component_trace(swapped)

        self.assertEqual(original_trace, swapped_trace)
        self.assertEqual(
            original_result["first_five"]["home"],
            swapped_result["first_five"]["away"],
        )
        self.assertEqual(
            original_result["full_game"]["away"],
            swapped_result["full_game"]["home"],
        )

    def test_owned_response_inputs_do_not_reseed_first_five_base(self):
        baseline = fixture()
        for side in ("home", "away"):
            baseline["baseball_input"][f"{side}_offense"][
                "full_lineup_expected_runs"
            ] = 4.25
        changed = copy.deepcopy(baseline)
        changed["baseball_input"]["home_offense"]["traffic_mean"] = 0.91
        changed["baseball_input"]["home_offense"]["damage_mean"] = 0.87

        baseline_result, baseline_trace = simulate_with_component_trace(baseline)
        changed_result, changed_trace = simulate_with_component_trace(changed)

        self.assertNotEqual(
            baseline_result["baseball_input_hash"],
            changed_result["baseball_input_hash"],
        )
        self.assertEqual(baseline_trace["duration"], changed_trace["duration"])
        self.assertEqual(baseline_trace["first"], changed_trace["first"])
        self.assertNotEqual(baseline_trace["late"], changed_trace["late"])

    def test_full_game_draws_are_exact_first_five_plus_late(self):
        captured_segments = []
        original = simulation_module._segment_summary

        def capture(home, away, sides):
            captured_segments.append((tuple(home), tuple(away)))
            return original(home, away, sides)

        with patch.object(simulation_module, "_segment_summary", side_effect=capture):
            simulate_game(fixture())

        first, full = captured_segments
        _, trace = simulate_with_component_trace(fixture())
        late_home = tuple(row[1] for row in trace["late"][0::2])
        late_away = tuple(row[1] for row in trace["late"][1::2])
        self.assertEqual(
            full[0],
            tuple(value + extra for value, extra in zip(first[0], late_home)),
        )
        self.assertEqual(
            full[1],
            tuple(value + extra for value, extra in zip(first[1], late_away)),
        )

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
                    "late_tail_sigma": 0.60,
                }
            )

        baseline, baseline_first_five_trace = simulate_with_first_five_trace(
            baseline_payload
        )
        exposed, exposed_first_five_trace = simulate_with_first_five_trace(
            exposed_payload
        )

        self.assertEqual(len(baseline_first_five_trace), 20_000)
        self.assertEqual(baseline_first_five_trace, exposed_first_five_trace)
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

    def test_late_score_adds_tail_sigma_after_existing_uncertainty_bound(self):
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
            simulation_module._bounded_uncertainty_sigma(existing_raw_sigma) + 0.45,
        )
        self.assertTrue(math.isfinite(incremental_sigma))
        self.assertGreaterEqual(incremental_sigma, 0.0)

    def test_late_tail_sigma_widens_tail_with_common_random_numbers(self):
        offense = simulation_module._SideInputs(
            "HOME",
            {},
            {"damage_mean": 0.38, "traffic_mean": 0.33},
            {},
        )
        baseline_pitching = simulation_module._SideInputs(
            "AWAY",
            {},
            {},
            {"late_runs": 2.0, "uncertainty": 0.12, "late_tail_sigma": 0.0},
        )
        exposed_pitching = simulation_module._SideInputs(
            "AWAY",
            {},
            {},
            {"late_runs": 2.0, "uncertainty": 0.12, "late_tail_sigma": 0.45},
        )
        context = {
            "traffic_multiplier": 1.0,
            "damage_multiplier": 1.0,
            "uncertainty": 0.04,
        }
        baseline_scores = []
        exposed_scores = []

        for index in range(10_000):
            material = f"late-tail-common:{index}"
            baseline_scores.append(
                simulation_module._late_score(
                    offense,
                    baseline_pitching,
                    15.0,
                    context,
                    simulation_module._StableRandom(material),
                )
            )
            exposed_scores.append(
                simulation_module._late_score(
                    offense,
                    exposed_pitching,
                    15.0,
                    context,
                    simulation_module._StableRandom(material),
                )
            )

        baseline = simulation_module._score_summary(baseline_scores)
        exposed = simulation_module._score_summary(exposed_scores)
        self.assertAlmostEqual(baseline["mean"], exposed["mean"], delta=0.20)
        self.assertGreater(
            exposed["p90"] - exposed["p50"],
            baseline["p90"] - baseline["p50"],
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
