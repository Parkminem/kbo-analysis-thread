import copy
import hashlib
import json
import math
from pathlib import Path
from statistics import NormalDist
import unittest
from unittest.mock import patch

from analysis_tools.model_v2 import market as market_module
from analysis_tools.model_v2 import simulation as simulation_module
from analysis_tools.model_v2.market import (
    MarketThresholdError,
    run_projection,
    translate_thresholds,
)
from analysis_tools.model_v2.simulation import simulate_game
from tests.model_v2.test_calibration_acceptance import (
    _module as _acceptance_module,
    acceptance_manifest,
    approval_manifest,
    expected_lineage,
)


ROOT = Path(__file__).parents[1]
SIMULATION_FIXTURE = ROOT / "fixtures" / "model_v2" / "simulation_input.json"
FITTED_FIXTURE = ROOT / "fixtures" / "model_v2" / "fitted_model.json"
THRESHOLD_FIXTURE = ROOT / "fixtures" / "model_v2" / "market_thresholds.json"


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def canonical_draw_hash(rows):
    records = []
    for row in rows:
        if isinstance(row, dict) and set(row) == {
            "first_home",
            "first_away",
            "full_home",
            "full_away",
        }:
            record = [
                row["first_home"],
                row["first_away"],
                row["full_home"],
                row["full_away"],
            ]
        elif isinstance(row, dict):
            record = [
                row["first_five"]["home"],
                row["first_five"]["away"],
                row["full_game"]["home"],
                row["full_game"]["away"],
            ]
        else:
            record = list(row)
        records.append(record)
    encoded = json.dumps(
        records,
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def priority_guardrail_policy():
    return {
        "minimum_bullpen_confidence": 0.20,
        "weak_under_edge_ceiling": 0.05,
        "newcomer_max_outs": 45,
        "newcomer_max_pitch_mix_opportunities": 200,
        "starter_survival_minimum_edge": 0.08,
        "starter_uncertainty_threshold": 0.35,
        "full_game_bullpen_tail_advantage": 0.10,
        "late_bullpen_tail_risk_threshold": 0.35,
    }


def legacy_priority_guardrail_policy():
    return {
        "minimum_bullpen_confidence": 0.20,
        "weak_under_edge_ceiling": 0.05,
        "newcomer_max_outs": 45,
        "newcomer_max_pitch_mix_opportunities": 200,
    }


def run_conversion_v2(
    *,
    home_active=True,
    home_supported=True,
    away_active=True,
    away_supported=True,
    status="available",
):
    def component(value=0.05, opportunities=100, prior=0.0):
        return {
            "value": value,
            "opportunities": opportunities,
            "prior": prior,
            "observed": True,
            "eligible": True,
        }

    def side(active, supported):
        visual_lift = 0.05 if active else 0.0
        return {
            "response_active": active,
            "supported": supported,
            "conversion_support_score": None if status == "artifact_unavailable" else 0.10,
            "confidence": 0.0 if status == "artifact_unavailable" else 0.80,
            "activation_threshold": None if status == "artifact_unavailable" else 0.01,
            "support_threshold": None if status == "artifact_unavailable" else 0.05,
            "minimum_confidence": None if status == "artifact_unavailable" else 0.70,
            "components": {
                "traffic_lift": component(visual_lift),
                "damage_lift": component(visual_lift),
                "conversion_lift": component(visual_lift),
                "top_six_extra_base_hit_density": component(0.12, prior=0.075),
                "top_six_adjacency": {
                    "connected_pairs": 4,
                    "lineup_break_count": 1,
                    "opportunities": 5,
                    "prior": 0.5,
                    "observed": True,
                    "eligible": True,
                },
                "ground_ball_double_play_exposure": component(0.06, prior=0.045),
                "runner_advancement": {
                    "value": None,
                    "opportunities": 0,
                    "prior": 0.0,
                    "observed": False,
                    "eligible": False,
                },
            },
            "coverage": {
                "visual_players": 7,
                "lineup_size": 9,
                "effective_plate_appearances": 200,
            },
        }

    return {
        "schema_version": "run-conversion-gate.v2",
        "status": status,
        "reason": (
            "run_conversion_support_artifact_unavailable"
            if status == "artifact_unavailable"
            else None
        ),
        "home": side(home_active, home_supported),
        "away": side(away_active, away_supported),
        "aggregation_policy": {
            "full_game_side": "selected_team",
            "full_game_handicap": "displayed_selected_team",
            "first_five_handicap": "displayed_selected_team",
            "full_game_total_over": "any_active_team_supported",
            "first_five_total_over": "any_active_team_supported",
            "total_under": "not_applicable",
        },
    }


def starter_guardrail_context(
    *,
    home_exit=0.40,
    away_exit=0.35,
    home_uncertainty=0.35,
    away_uncertainty=0.20,
    home_risk=0.20,
    away_risk=0.30,
    home_confidence=0.50,
    away_confidence=0.50,
):
    return {
        "priority_guardrails": priority_guardrail_policy(),
        "starter_survival": {
            "home": {
                "expected_outs": 15.0,
                "exit_before_5": home_exit,
                "uncertainty": home_uncertainty,
            },
            "away": {
                "expected_outs": 16.0,
                "exit_before_5": away_exit,
                "uncertainty": away_uncertainty,
            },
        },
        "bullpen_tail_risk": {
            "home": {
                "risk": home_risk,
                "variance_weight": 0.45,
                "effective_sigma": 0.45 * home_risk,
            },
            "away": {
                "risk": away_risk,
                "variance_weight": 0.45,
                "effective_sigma": 0.45 * away_risk,
            },
        },
        "bullpen_confidence": {
            "home": home_confidence,
            "away": away_confidence,
        },
    }


def simulation_with_selections(
    simulation,
    *,
    full_home_wins,
    first_home_wins,
    home_win_margin=2,
):
    result = copy.deepcopy(simulation)
    result["draws"] = []
    for index in range(100):
        if index < full_home_wins:
            full_home, full_away = 4 + home_win_margin, 4
        else:
            full_home, full_away = 2, 4
        if index < first_home_wins:
            first_home, first_away = 3, 1
        else:
            first_home, first_away = 1, 3
        result["draws"].append(
            {
                "full_home": full_home,
                "full_away": full_away,
                "first_home": first_home,
                "first_away": first_away,
            }
        )
    result["first_five"]["home_win_probability"] = first_home_wins / 100
    result["first_five"]["away_win_probability"] = 1 - first_home_wins / 100
    return result


def simulation_with_under_probability(simulation, under_count):
    result = copy.deepcopy(simulation)
    result["draws"] = [
        {
            "full_home": 4 if index < under_count else 5,
            "full_away": 4,
            "first_home": 2,
            "first_away": 2,
        }
        for index in range(100)
    ]
    return result


def simulation_with_total_counts(
    simulation,
    *,
    under_count,
    over_count,
    push_count,
):
    result = copy.deepcopy(simulation)
    result["draws"] = [
        *(
            {
                "full_home": 3,
                "full_away": 4,
                "first_home": 2,
                "first_away": 2,
            }
            for _ in range(under_count)
        ),
        *(
            {
                "full_home": 5,
                "full_away": 4,
                "first_home": 2,
                "first_away": 2,
            }
            for _ in range(over_count)
        ),
        *(
            {
                "full_home": 4,
                "full_away": 4,
                "first_home": 2,
                "first_away": 2,
            }
            for _ in range(push_count)
        ),
    ]
    return result


class MarketTranslationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pregame = read_json(SIMULATION_FIXTURE)
        cls.fitted = read_json(FITTED_FIXTURE)
        cls.thresholds = read_json(THRESHOLD_FIXTURE)
        cls.simulation = simulate_game(cls.pregame)

    def translate_legacy(self, thresholds, priority_context, **kwargs):
        try:
            return translate_thresholds(
                self.simulation,
                thresholds,
                priority_context=priority_context,
                **kwargs,
            )
        except MarketThresholdError as error:
            self.fail(f"approved legacy context was rejected: {error}")

    def test_verified_shadow_lifecycle_clears_only_first_five_quarantine(self):
        acceptance = acceptance_manifest()
        lifecycle = _acceptance_module(self).resolve_calibration_lifecycle(
            acceptance=acceptance,
            approval=approval_manifest(acceptance["sha256"]),
            expected=expected_lineage(),
        )

        result = translate_thresholds(
            self.simulation,
            {"first_five_total": 4.5},
            priority_context={"calibration_lifecycle": lifecycle},
            calibration_expected_lineage=expected_lineage(),
            calibration_scheduled_first_pitch=(
                "2026-07-21T18:30:00+09:00"
            ),
            calibration_max_age_days=30,
        )

        self.assertNotIn(
            "first_five_total_calibration_pending",
            {row["reason"] for row in result["priority_blocks"]},
        )

    def test_available_conversion_gate_requires_its_own_passing_decision(self):
        lifecycle = _acceptance_module(self).resolve_calibration_lifecycle(
            acceptance=acceptance_manifest(),
            approval=None,
            expected=expected_lineage(),
        )
        context = {
            "calibration_lifecycle": lifecycle,
            "run_conversion_gate": run_conversion_v2(
                home_active=True,
                home_supported=True,
                away_active=False,
                away_supported=False,
            ),
        }

        with self.assertRaisesRegex(
            MarketThresholdError, "run-conversion.*lifecycle"
        ):
            translate_thresholds(
                self.simulation,
                {"full_game_total": 8.5},
                priority_context=context,
                calibration_expected_lineage=expected_lineage(),
                calibration_scheduled_first_pitch=(
                    "2026-07-21T18:30:00+09:00"
                ),
                calibration_max_age_days=30,
            )

    def complete_legacy_evaluation(self, thresholds, priority_context):
        evaluation = self.translate_legacy(thresholds, priority_context)
        snapshot = market_module.normalize_thresholds(thresholds)
        evaluation["threshold_snapshot"] = copy.deepcopy(thresholds)
        evaluation["provenance"] = dict(snapshot.provenance)
        return evaluation

    def complete_all_product_draw_evaluation(self):
        projection = self.simulation.to_dict()
        rows = [
            *((3, 1, 5, 3) for _ in range(5000)),
            *((1, 3, 3, 5) for _ in range(5000)),
        ]
        projection["draw_count"] = len(rows)
        projection["draws"] = rows
        projection["draw_hash"] = canonical_draw_hash(rows)
        projection["winner_summary"] = {
            "home_win_probability": 0.5,
            "away_win_probability": 0.5,
            "tie_probability": 0.0,
        }
        for segment in ("full_game", "first_five"):
            projection[segment].update(
                {
                    "home_win_probability": 0.5,
                    "away_win_probability": 0.5,
                    "tie_probability": 0.0,
                }
            )
        projection["first_five"]["home"] = {
            "mean": 2.0,
            "stddev": 1.0,
        }
        projection["first_five"]["away"] = {
            "mean": 2.0,
            "stddev": 1.0,
        }
        projection["score_summary"].update(
            {
                "full_game_total": {"mean": 8.0, "stddev": 0.0},
                "first_five_total": {"mean": 4.0, "stddev": 0.0},
            }
        )
        projection["margin_summary"] = {
            "mean": 0.0,
            "percentiles": {"p10": -2.0, "p90": 2.0},
        }
        home_team = projection["full_game"]["home_team"]
        thresholds = {
            "side": {"team_id": home_team},
            "full_game_total": 8.5,
            "first_five_total": 4.5,
            "full_game_handicap": {
                "team_id": home_team,
                "line": -1.5,
            },
            "first_five_handicap": {
                "team_id": home_team,
                "line": -1.5,
            },
        }
        context = {
            "priority_guardrails": legacy_priority_guardrail_policy()
        }
        evaluation = translate_thresholds(
            projection,
            thresholds,
            priority_context=context,
        )
        snapshot = market_module.normalize_thresholds(thresholds)
        evaluation["threshold_snapshot"] = copy.deepcopy(thresholds)
        evaluation["provenance"] = dict(snapshot.provenance)
        return evaluation, projection, context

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

    def test_integrated_market_accepts_all_tie_producer_fallback_only(self):
        pregame = copy.deepcopy(self.pregame)
        baseball = pregame["baseball_input"]
        for side in ("home", "away"):
            baseball[f"{side}_offense"]["first_five_runs"] = 0.0
            baseball["bullpen"][side]["bridge_runs"] = 0.0
            baseball["bullpen"][side]["late_runs"] = 0.0
        simulation = simulate_game(pregame)
        thresholds = {
            "side": {"team_id": simulation["full_game"]["home_team"]},
            "full_game_total": 8.5,
        }
        context = {
            "priority_guardrails": legacy_priority_guardrail_policy()
        }
        evaluation = translate_thresholds(
            simulation,
            thresholds,
            priority_context=context,
        )
        snapshot = market_module.normalize_thresholds(thresholds)
        evaluation["threshold_snapshot"] = copy.deepcopy(thresholds)
        evaluation["provenance"] = dict(snapshot.provenance)
        side = evaluation["products"]["full_game_side"]

        self.assertEqual(
            side["probabilities"],
            {"home": 0.0, "away": 0.0, "tie": 1.0},
        )
        self.assertEqual(
            side["conditional_probabilities"],
            {"home": 0.5, "away": 0.5},
        )
        try:
            validated = market_module.validated_integrated_market_evaluation(
                evaluation,
                simulation.to_dict(),
                context,
            )
        except MarketThresholdError as error:
            self.fail(f"all-tie producer fallback was rejected: {error}")
        self.assertEqual(validated, ())

        for conditional in (
            {"home": 1.0, "away": 0.0},
            {"home": 0.4, "away": 0.6},
        ):
            with self.subTest(conditional=conditional):
                forged = copy.deepcopy(evaluation)
                forged["products"]["full_game_side"][
                    "conditional_probabilities"
                ] = conditional

                with self.assertRaisesRegex(
                    MarketThresholdError,
                    "conditional probabilities contradict raw probabilities",
                ):
                    market_module.validated_integrated_market_evaluation(
                        forged,
                        simulation.to_dict(),
                        context,
                    )

    def test_numeric_conversion_overflow_fails_closed(self):
        self.assertIsNone(market_module._number_or_none(10**400))

        with self.assertRaises(MarketThresholdError):
            market_module._strict_nonnegative_number(
                10**400,
                "overflow probability",
            )
        with self.assertRaises(MarketThresholdError):
            market_module._strict_finite_number(
                10**400,
                "overflow summary",
            )
        with self.assertRaises(MarketThresholdError):
            market_module._strict_probability(10**400)
        with self.assertRaises(MarketThresholdError):
            market_module._first_five_under_conflict(
                {
                    "first_five_total": {
                        "probabilities": {
                            "under": 0.6,
                            "over": 0.4,
                            "push": 0.0,
                        }
                    }
                },
                {
                    "first_five": {
                        "home_win_probability": 0.6,
                        "away_win_probability": 0.4,
                        "home": {"p75": 10**400},
                    }
                },
                {"home": 0.2, "away": 0.2},
            )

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
        displayed = result["products"]["full_game_handicap"][
            "displayed_selection"
        ]
        self.assertIn(
            {
                "kind": "handicap",
                "team_id": displayed["team_id"],
                "line": displayed["line"],
                "reason": "linked_side_priority_ineligible",
            },
            result["priority_blocks"],
        )

    def test_first_five_total_is_always_quarantined_without_changing_product(self):
        thresholds = {
            "full_game_total": 8.5,
            "first_five_total": 4.5,
        }

        result = translate_thresholds(
            self.simulation,
            thresholds,
            priority_context={
                "first_five_calibration": {
                    "status": "shadow_monitoring",
                    "approved": True,
                }
            },
        )
        baseline = translate_thresholds(
            self.simulation,
            {"first_five_total": 4.5},
        )

        self.assertEqual(
            result["products"]["first_five_total"],
            baseline["products"]["first_five_total"],
        )
        self.assertIn(
            {
                "kind": "total",
                "segment": "first_five",
                "reason": "first_five_total_calibration_pending",
            },
            result["priority_blocks"],
        )
        self.assertEqual(
            set(result["products"]["first_five_total"]["probabilities"]),
            {"over", "under", "push"},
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
                "priority_guardrails": legacy_priority_guardrail_policy(),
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
            ("side", "first_five", "run_conversion_gate_failed"),
            ("handicap", "full_game", "run_conversion_gate_failed"),
            ("total", "full_game", "run_conversion_gate_failed"),
            ("total", "first_five", "run_conversion_gate_failed"),
        }
        self.assertTrue(expected.issubset(blocked))

    def test_v2_conversion_gate_maps_side_and_both_displayed_handicaps(self):
        context = {
            "priority_guardrails": legacy_priority_guardrail_policy(),
            "run_conversion_gate": run_conversion_v2(
                home_active=True,
                home_supported=True,
                away_active=True,
                away_supported=False,
            ),
        }
        with patch("analysis_tools.model_v2.market._normal_tail", return_value=0.4):
            result = translate_thresholds(
                self.simulation,
                {
                    "side": {"team_id": "LG"},
                    "full_game_handicap": {"team_id": "LG", "line": -1.5},
                    "first_five_handicap": {"team_id": "LG", "line": -1.5},
                },
                priority_context=context,
            )

        conversion_blocks = [
            row for row in result["priority_blocks"]
            if row["reason"] == "run_conversion_gate_failed"
        ]
        self.assertNotIn(
            {"kind": "side", "segment": "full_game", "reason": "run_conversion_gate_failed"},
            conversion_blocks,
        )
        self.assertEqual(
            [
                (row["kind"], row["segment"], row.get("team_id"), row.get("line"))
                for row in conversion_blocks
            ],
            [
                ("handicap", "full_game", "DOO", 1.5),
                ("handicap", "first_five", "DOO", 1.5),
            ],
        )
        self.assertFalse(any(
            row.get("kind") == "side" and row.get("segment") == "first_five"
            for row in result["priority_blocks"]
        ))

    def test_v2_conversion_gate_blocks_only_over_when_all_active_teams_unsupported(self):
        unsupported = {
            "priority_guardrails": legacy_priority_guardrail_policy(),
            "run_conversion_gate": run_conversion_v2(
                home_active=True,
                home_supported=False,
                away_active=False,
                away_supported=False,
            ),
        }
        mixed = {
            "priority_guardrails": legacy_priority_guardrail_policy(),
            "run_conversion_gate": run_conversion_v2(
                home_active=True,
                home_supported=False,
                away_active=True,
                away_supported=True,
            ),
        }
        for product, line, segment in (
            ("full_game_total", 4.5, "full_game"),
            ("first_five_total", 2.5, "first_five"),
        ):
            with self.subTest(product=product):
                blocked = translate_thresholds(
                    self.simulation, {product: line}, priority_context=unsupported
                )
                self.assertIn(
                    {"kind": "total", "segment": segment, "reason": "run_conversion_gate_failed"},
                    blocked["priority_blocks"],
                )
                allowed = translate_thresholds(
                    self.simulation, {product: line}, priority_context=mixed
                )
                self.assertFalse(any(
                    row["reason"] == "run_conversion_gate_failed"
                    for row in allowed["priority_blocks"]
                ))

                under = translate_thresholds(
                    self.simulation, {product: 20.5}, priority_context=unsupported
                )
                self.assertFalse(any(
                    row["reason"] == "run_conversion_gate_failed"
                    for row in under["priority_blocks"]
                ))

    def test_v2_unavailable_gate_uses_distinct_fail_closed_reason_only_for_active_claims(self):
        context = {
            "priority_guardrails": legacy_priority_guardrail_policy(),
            "run_conversion_gate": run_conversion_v2(
                home_active=True,
                home_supported=False,
                away_active=False,
                away_supported=False,
                status="artifact_unavailable",
            ),
        }
        result = translate_thresholds(
            self.simulation,
            {"side": {"team_id": "LG"}, "full_game_total": 4.5},
            priority_context=context,
        )
        self.assertEqual(
            [row["reason"] for row in result["priority_blocks"]
             if row["reason"].startswith("run_conversion")],
            [
                "run_conversion_support_artifact_unavailable",
                "run_conversion_support_artifact_unavailable",
            ],
        )

        inactive = copy.deepcopy(context)
        inactive["run_conversion_gate"]["home"]["response_active"] = False
        for name in ("traffic_lift", "damage_lift", "conversion_lift"):
            inactive["run_conversion_gate"]["home"]["components"][name]["value"] = 0.0
        result = translate_thresholds(
            self.simulation,
            {"side": {"team_id": "LG"}, "full_game_total": 4.5},
            priority_context=inactive,
        )
        self.assertFalse(any(
            row["reason"] == "run_conversion_support_artifact_unavailable"
            for row in result["priority_blocks"]
        ))

    def test_conversion_gate_changes_only_priority_blocks_not_product_probabilities(self):
        baseline_evaluation, projection, base_context = (
            self.complete_all_product_draw_evaluation()
        )
        supported = {
            **base_context,
            "run_conversion_gate": run_conversion_v2(),
        }
        unsupported = {
            **base_context,
            "run_conversion_gate": run_conversion_v2(
                home_supported=False, away_supported=False
            ),
        }
        thresholds = baseline_evaluation["threshold_snapshot"]
        supported_projection = copy.deepcopy(projection)
        unsupported_projection = copy.deepcopy(projection)
        allowed = translate_thresholds(
            supported_projection, thresholds, priority_context=supported
        )
        blocked = translate_thresholds(
            unsupported_projection, thresholds, priority_context=unsupported
        )

        def score_arrays(value):
            return tuple(tuple(row[index] for row in value["draws"]) for index in range(4))

        def public_probabilities(value):
            return {
                name: product["probabilities"]
                for name, product in value["products"].items()
            }

        def product_brier_inputs(value):
            fields = {
                "full_game_side": ("home", "away", "tie"),
                "full_game_handicap": ("cover", "no_cover"),
                "first_five_handicap": ("cover", "no_cover"),
                "full_game_total": ("over", "under", "push"),
                "first_five_total": ("over", "under", "push"),
            }
            return {
                name: tuple(product["probabilities"][field] for field in fields[name])
                for name, product in value["products"].items()
            }

        def canonical_bytes(value):
            return json.dumps(
                value,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")

        self.assertEqual(
            canonical_bytes(supported_projection["draws"]),
            canonical_bytes(unsupported_projection["draws"]),
        )
        self.assertEqual(
            canonical_bytes(score_arrays(supported_projection)),
            canonical_bytes(score_arrays(unsupported_projection)),
        )
        self.assertEqual(
            canonical_draw_hash(supported_projection["draws"]),
            canonical_draw_hash(unsupported_projection["draws"]),
        )
        self.assertEqual(
            json.dumps(allowed["products"], sort_keys=True, separators=(",", ":")),
            json.dumps(blocked["products"], sort_keys=True, separators=(",", ":")),
        )
        self.assertEqual(
            canonical_bytes(public_probabilities(allowed)),
            canonical_bytes(public_probabilities(blocked)),
        )
        self.assertEqual(
            canonical_bytes(product_brier_inputs(allowed)),
            canonical_bytes(product_brier_inputs(blocked)),
        )
        self.assertNotEqual(allowed["priority_blocks"], blocked["priority_blocks"])

    def test_v2_conversion_gate_rejects_unknown_missing_nonfinite_bool_and_count_incoherence(self):
        cases = []
        unknown = run_conversion_v2()
        unknown["unknown"] = 1
        cases.append(unknown)
        missing = run_conversion_v2()
        del missing["home"]["coverage"]
        cases.append(missing)
        nonfinite = run_conversion_v2()
        nonfinite["home"]["conversion_support_score"] = float("nan")
        cases.append(nonfinite)
        boolean = run_conversion_v2()
        boolean["home"]["coverage"]["visual_players"] = True
        cases.append(boolean)
        incoherent = run_conversion_v2()
        incoherent["home"]["components"]["top_six_adjacency"]["lineup_break_count"] = 0
        cases.append(incoherent)
        unsupported_confidence = run_conversion_v2()
        unsupported_confidence["home"]["confidence"] = 0.69
        unsupported_confidence["home"]["minimum_confidence"] = 0.70
        unsupported_confidence["home"]["supported"] = True
        cases.append(unsupported_confidence)
        for gate in cases:
            with self.subTest(gate=gate), self.assertRaises(MarketThresholdError):
                translate_thresholds(
                    self.simulation,
                    {"full_game_total": 4.5},
                    priority_context={
                        "priority_guardrails": legacy_priority_guardrail_policy(),
                        "run_conversion_gate": gate,
                    },
                )

    def test_conversion_gate_uses_flipped_handicap_selection_team(self):
        cases = (
            (
                "displayed team supported",
                {"home": {"supported": False}, "away": {"supported": True}},
                False,
            ),
            (
                "displayed team unsupported",
                {"home": {"supported": True}, "away": {"supported": False}},
                True,
            ),
        )

        for label, support, should_block in cases:
            with self.subTest(label=label), patch(
                "analysis_tools.model_v2.market._normal_tail",
                return_value=0.4,
            ):
                result = translate_thresholds(
                    self.simulation,
                    {"full_game_handicap": {"team_id": "LG", "line": -1.5}},
                    priority_context={
                        "priority_guardrails": legacy_priority_guardrail_policy(),
                        "run_conversion_gate": support,
                    },
                )

            handicap = result["products"]["full_game_handicap"]
            self.assertEqual(
                handicap["displayed_selection"],
                {
                    "team_id": "DOO",
                    "line": 1.5,
                    "selection_probability": 0.6,
                },
            )
            conversion_blocks = [
                block
                for block in result["priority_blocks"]
                if block["reason"] == "run_conversion_gate_failed"
                and block["kind"] == "handicap"
            ]
            if should_block:
                self.assertEqual(
                    conversion_blocks,
                    [
                        {
                            "kind": "handicap",
                            "segment": "full_game",
                            "team_id": "DOO",
                            "line": 1.5,
                            "reason": "run_conversion_gate_failed",
                        }
                    ],
                )
            else:
                self.assertEqual(conversion_blocks, [])

    def test_first_five_under_is_blocked_when_selected_side_has_four_run_collapse_path(self):
        result = translate_thresholds(
            self.simulation,
            {"first_five_total": 5.5},
            priority_context={
                "priority_guardrails": legacy_priority_guardrail_policy(),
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
                "priority_guardrails": legacy_priority_guardrail_policy(),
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

    def test_public_weak_under_gate_includes_just_inside_five_point_edge(self):
        products = {
            "full_game_total": {
                "line": 8.5,
                "probabilities": {
                    "under": 0.549999,
                    "over": 0.450001,
                    "push": 0.0,
                }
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

    def test_weak_under_gate_uses_unrounded_probability_from_translation(self):
        simulation = self.simulation.to_dict()
        target_under = 0.5500004
        line = 8.5
        simulation["score_summary"]["full_game_total"] = {
            "mean": line - NormalDist().inv_cdf(target_under),
            "stddev": 1.0,
        }
        context = starter_guardrail_context(
            home_risk=0.90,
            away_risk=0.10,
        )
        result = translate_thresholds(
            simulation,
            {"full_game_total": line},
            priority_context=context,
        )

        self.assertEqual(
            result["products"]["full_game_total"]["probabilities"]["under"],
            0.55,
        )
        self.assertNotIn(
            "weak_under_late_bullpen_tail_risk",
            {block["reason"] for block in result["priority_blocks"]},
        )
        self.assertNotIn("_decision_probabilities", json.dumps(result))

    def test_handicap_display_uses_unrounded_probability_from_translation(self):
        context = starter_guardrail_context(
            home_exit=0.20,
            away_exit=0.40,
            home_uncertainty=0.50,
            away_uncertainty=0.10,
            home_risk=0.30,
            away_risk=0.30,
        )

        with patch(
            "analysis_tools.model_v2.market._normal_tail",
            return_value=0.4999996,
        ):
            result = translate_thresholds(
                self.simulation,
                {"full_game_handicap": {"team_id": "LG", "line": -1.5}},
                priority_context=context,
            )

        self.assertEqual(
            result["products"]["full_game_handicap"]["probabilities"],
            {"cover": 0.5, "no_cover": 0.5},
        )
        self.assertEqual(
            result["products"]["full_game_handicap"]["displayed_selection"],
            {
                "team_id": "DOO",
                "line": 1.5,
                "selection_probability": 0.5000004,
            },
        )
        self.assertEqual(
            [
                priority
                for priority in result["priorities"]
                if priority["kind"] == "handicap"
            ],
            [
                {
                    "kind": "handicap",
                    "team_id": "DOO",
                    "line": 1.5,
                    "probability": 0.5000004,
                }
            ],
        )
        self.assertIn(
            {
                "kind": "handicap",
                "segment": "full_game",
                "team_id": "DOO",
                "line": 1.5,
                "reason": "starter_survival_uncertainty_gate",
            },
            result["priority_blocks"],
        )
        self.assertNotIn("_decision_probabilities", json.dumps(result))

    def test_flipped_handicap_opposite_selected_side_is_not_prioritized(self):
        with patch(
            "analysis_tools.model_v2.market._normal_tail",
            return_value=0.4999996,
        ):
            result = translate_thresholds(
                self.simulation,
                {
                    "side": {"team_id": "LG"},
                    "full_game_handicap": {
                        "team_id": "LG",
                        "line": -1.5,
                    },
                },
                priority_policy={
                    "calibration_status": "calibrated",
                    "minimum_no_tie_probability": 0.51,
                    "minimum_win_probability_gap": 0.01,
                    "require_v1_v2_direction_agreement": False,
                },
            )

        self.assertEqual(
            result["products"]["full_game_handicap"]["displayed_selection"],
            {
                "team_id": "DOO",
                "line": 1.5,
                "selection_probability": 0.5000004,
            },
        )
        self.assertIn(
            {"kind": "side", "team_id": "LG"},
            [
                {"kind": priority["kind"], "team_id": priority["team_id"]}
                for priority in result["priorities"]
            ],
        )
        self.assertNotIn(
            "handicap",
            {priority["kind"] for priority in result["priorities"]},
        )
        self.assertNotIn(
            "linked_side_priority_ineligible",
            {block["reason"] for block in result["priority_blocks"]},
        )

    def test_handicap_decision_metadata_rejects_malformed_probabilities(self):
        valid_product = {
            "team_id": "LG",
            "line": -1.5,
            "probabilities": {"cover": 0.5, "no_cover": 0.5},
        }
        invalid_cases = (
            {"cover": 0.4},
            {"cover": 0.4, "no_cover": 0.6, "extra": 0.0},
            {"cover": True, "no_cover": 0.6},
            {"cover": math.nan, "no_cover": 0.6},
            {"cover": math.inf, "no_cover": 0.6},
            {"cover": -0.1, "no_cover": 0.6},
            {"cover": 1.1, "no_cover": 0.6},
            {"cover": 0.4, "no_cover": False},
        )

        for probabilities in invalid_cases:
            with self.subTest(probabilities=probabilities):
                product = {
                    **valid_product,
                    "_decision_probabilities": probabilities,
                }
                with self.assertRaises(MarketThresholdError):
                    market_module._displayed_handicap_selection(
                        product,
                        {"home_team": "LG", "away_team": "DOO"},
                    )

    def test_decision_metadata_requires_unit_sum_and_public_rounding_coherence(self):
        invalid_cases = (
            (
                {
                    "probabilities": {"cover": 0.4, "no_cover": 0.4},
                    "_decision_probabilities": {
                        "cover": 0.4,
                        "no_cover": 0.4,
                    },
                },
                {"cover", "no_cover"},
            ),
            (
                {
                    "probabilities": {"cover": 0.6, "no_cover": 0.4},
                    "_decision_probabilities": {
                        "cover": 0.4999996,
                        "no_cover": 0.5000004,
                    },
                },
                {"cover", "no_cover"},
            ),
            (
                {
                    "probabilities": {
                        "under": 0.4,
                        "over": 0.4,
                        "push": 0.0,
                    },
                    "_decision_probabilities": {
                        "under": 0.4,
                        "over": 0.4,
                        "push": 0.0,
                    },
                },
                {"under", "over", "push"},
            ),
            (
                {
                    "probabilities": {
                        "under": 0.56,
                        "over": 0.44,
                        "push": 0.0,
                    },
                    "_decision_probabilities": {
                        "under": 0.5500004,
                        "over": 0.4499996,
                        "push": 0.0,
                    },
                },
                {"under", "over", "push"},
            ),
        )

        for product, fields in invalid_cases:
            with self.subTest(product=product):
                with self.assertRaises(MarketThresholdError):
                    market_module._decision_probabilities(product, fields)

    def test_handicap_display_contract_must_match_unrounded_decision(self):
        valid_product = {
            "team_id": "LG",
            "line": -1.5,
            "probabilities": {"cover": 0.5, "no_cover": 0.5},
            "_decision_probabilities": {
                "cover": 0.4999996,
                "no_cover": 0.5000004,
            },
        }
        invalid_selections = (
            {
                "team_id": "LG",
                "line": -1.5,
                "selection_probability": 0.5000004,
            },
            {
                "team_id": "DOO",
                "line": -1.5,
                "selection_probability": 0.5000004,
            },
            {
                "team_id": "DOO",
                "line": 1.5,
                "selection_probability": 0.5,
            },
        )

        for displayed_selection in invalid_selections:
            with self.subTest(displayed_selection=displayed_selection):
                with self.assertRaises(MarketThresholdError):
                    market_module._displayed_handicap_selection(
                        {
                            **valid_product,
                            "displayed_selection": displayed_selection,
                        },
                        {"home_team": "LG", "away_team": "DOO"},
                    )

    def test_fragile_first_five_side_is_blocked_at_inclusive_boundaries(self):
        simulation = simulation_with_selections(
            self.simulation.to_dict(),
            full_home_wins=60,
            first_home_wins=60,
        )
        context = starter_guardrail_context(
            home_exit=0.50,
            away_exit=0.50,
            home_uncertainty=0.50,
            away_uncertainty=0.25,
        )
        context["priority_guardrails"].update(
            {
                "starter_survival_minimum_edge": 0.0,
                "starter_uncertainty_threshold": 0.50,
            }
        )

        result = translate_thresholds(
            simulation,
            {"full_game_total": 8.5},
            priority_context=context,
        )

        self.assertIn(
            {
                "kind": "side",
                "segment": "first_five",
                "team_id": "LG",
                "reason": "starter_survival_uncertainty_gate",
            },
            result["priority_blocks"],
        )

    def test_fragile_survival_edge_without_uncertainty_does_not_block(self):
        simulation = simulation_with_selections(
            self.simulation.to_dict(),
            full_home_wins=60,
            first_home_wins=60,
        )
        context = starter_guardrail_context(
            home_exit=0.50,
            away_exit=0.50,
            home_uncertainty=0.25,
            away_uncertainty=0.25,
        )
        context["priority_guardrails"].update(
            {
                "starter_survival_minimum_edge": 0.0,
                "starter_uncertainty_threshold": 0.50,
            }
        )

        result = translate_thresholds(
            simulation,
            {"full_game_total": 8.5},
            priority_context=context,
        )

        self.assertNotIn(
            "starter_survival_uncertainty_gate",
            {block["reason"] for block in result["priority_blocks"]},
        )

    def test_positive_survival_edge_above_zero_is_not_fragile(self):
        simulation = simulation_with_selections(
            self.simulation.to_dict(),
            full_home_wins=60,
            first_home_wins=60,
        )
        context = starter_guardrail_context(
            home_exit=0.25,
            away_exit=0.25 + 2.0 ** -50,
            home_uncertainty=0.50,
            away_uncertainty=0.25,
        )
        context["priority_guardrails"].update(
            {
                "starter_survival_minimum_edge": 0.0,
                "starter_uncertainty_threshold": 0.50,
            }
        )

        result = translate_thresholds(
            simulation,
            {"full_game_total": 8.5},
            priority_context=context,
        )

        self.assertNotIn(
            "starter_survival_uncertainty_gate",
            {block["reason"] for block in result["priority_blocks"]},
        )

    def test_uncertainty_immediately_below_threshold_does_not_block(self):
        simulation = simulation_with_selections(
            self.simulation.to_dict(),
            full_home_wins=60,
            first_home_wins=60,
        )
        context = starter_guardrail_context(
            home_exit=0.50,
            away_exit=0.50,
            home_uncertainty=math.nextafter(0.50, 0.0),
            away_uncertainty=0.25,
        )
        context["priority_guardrails"].update(
            {
                "starter_survival_minimum_edge": 0.0,
                "starter_uncertainty_threshold": 0.50,
            }
        )

        result = translate_thresholds(
            simulation,
            {"full_game_total": 8.5},
            priority_context=context,
        )

        self.assertNotIn(
            "starter_survival_uncertainty_gate",
            {block["reason"] for block in result["priority_blocks"]},
        )

    def test_robust_starter_survival_edge_remains_eligible(self):
        simulation = simulation_with_selections(
            self.simulation.to_dict(),
            full_home_wins=60,
            first_home_wins=60,
        )
        context = starter_guardrail_context(
            home_exit=0.20,
            away_exit=0.40,
            home_uncertainty=0.90,
            away_uncertainty=0.10,
        )

        result = translate_thresholds(
            simulation,
            {"full_game_total": 8.5},
            priority_context=context,
        )

        self.assertNotIn(
            "starter_survival_uncertainty_gate",
            {block["reason"] for block in result["priority_blocks"]},
        )

    def test_full_game_side_survives_with_bullpen_tail_advantage(self):
        simulation = simulation_with_selections(
            self.simulation.to_dict(),
            full_home_wins=60,
            first_home_wins=60,
        )
        context = starter_guardrail_context(
            home_exit=0.50,
            away_exit=0.50,
            home_uncertainty=0.50,
            away_uncertainty=0.25,
            home_risk=0.0,
            away_risk=0.25,
        )
        context["priority_guardrails"].update(
            {
                "starter_survival_minimum_edge": 0.0,
                "starter_uncertainty_threshold": 0.50,
                "full_game_bullpen_tail_advantage": 0.125,
            }
        )

        result = translate_thresholds(
            simulation,
            {"side": {"team_id": "LG"}},
            priority_context=context,
        )

        self.assertNotIn(
            ("side", "full_game"),
            {
                (block["kind"], block.get("segment"))
                for block in result["priority_blocks"]
                if block["reason"] == "starter_survival_uncertainty_gate"
            },
        )
        self.assertIn(
            {
                "kind": "side",
                "segment": "first_five",
                "team_id": "LG",
                "reason": "starter_survival_uncertainty_gate",
            },
            result["priority_blocks"],
        )

    def test_full_game_side_is_blocked_without_bullpen_tail_advantage(self):
        simulation = simulation_with_selections(
            self.simulation.to_dict(),
            full_home_wins=60,
            first_home_wins=60,
        )
        context = starter_guardrail_context(
            home_exit=0.50,
            away_exit=0.50,
            home_uncertainty=0.50,
            away_uncertainty=0.25,
            home_risk=0.25,
            away_risk=0.25,
        )
        context["priority_guardrails"].update(
            {
                "starter_survival_minimum_edge": 0.0,
                "starter_uncertainty_threshold": 0.50,
                "full_game_bullpen_tail_advantage": 0.0,
            }
        )

        result = translate_thresholds(
            simulation,
            {"side": {"team_id": "LG"}},
            priority_context=context,
        )

        self.assertIn(
            {
                "kind": "side",
                "segment": "full_game",
                "team_id": "LG",
                "reason": "starter_survival_uncertainty_gate",
            },
            result["priority_blocks"],
        )

    def test_positive_tail_advantage_above_zero_preserves_full_game_side(self):
        simulation = simulation_with_selections(
            self.simulation.to_dict(),
            full_home_wins=60,
            first_home_wins=60,
        )
        context = starter_guardrail_context(
            home_exit=0.50,
            away_exit=0.50,
            home_uncertainty=0.50,
            away_uncertainty=0.25,
            home_risk=math.nextafter(0.25, 0.0),
            away_risk=0.25,
        )
        context["priority_guardrails"].update(
            {
                "starter_survival_minimum_edge": 0.0,
                "starter_uncertainty_threshold": 0.50,
                "full_game_bullpen_tail_advantage": 0.0,
            }
        )

        result = translate_thresholds(
            simulation,
            {"side": {"team_id": "LG"}},
            priority_context=context,
        )

        self.assertNotIn(
            ("side", "full_game"),
            {
                (block["kind"], block.get("segment"))
                for block in result["priority_blocks"]
                if block["reason"] == "starter_survival_uncertainty_gate"
            },
        )

    def test_starter_handicap_gate_uses_displayed_probability_flip(self):
        simulation = simulation_with_selections(
            self.simulation.to_dict(),
            full_home_wins=100,
            first_home_wins=100,
            home_win_margin=1,
        )
        context = starter_guardrail_context(
            home_exit=0.20,
            away_exit=0.40,
            home_uncertainty=0.50,
            away_uncertainty=0.10,
            home_risk=0.30,
            away_risk=0.30,
        )

        result = translate_thresholds(
            simulation,
            {"full_game_handicap": {"team_id": "LG", "line": -1.5}},
            priority_context=context,
        )

        self.assertIn(
            {
                "kind": "handicap",
                "segment": "full_game",
                "team_id": "DOO",
                "line": 1.5,
                "reason": "starter_survival_uncertainty_gate",
            },
            result["priority_blocks"],
        )

    def test_starter_gate_evaluates_divergent_product_selections_independently(self):
        simulation = simulation_with_selections(
            self.simulation.to_dict(),
            full_home_wins=60,
            first_home_wins=40,
            home_win_margin=1,
        )
        context = starter_guardrail_context(
            home_exit=0.45,
            away_exit=0.35,
            home_uncertainty=0.50,
            away_uncertainty=0.10,
            home_risk=0.30,
            away_risk=0.30,
        )

        result = translate_thresholds(
            simulation,
            {
                "side": {"team_id": "LG"},
                "full_game_handicap": {"team_id": "LG", "line": -1.5},
            },
            priority_context=context,
        )

        starter_blocks = {
            (block["kind"], block["segment"], block.get("team_id"))
            for block in result["priority_blocks"]
            if block["reason"] == "starter_survival_uncertainty_gate"
        }
        self.assertEqual(starter_blocks, {("side", "full_game", "LG")})

    def test_weak_under_at_inclusive_edge_is_blocked_by_late_tail_risk(self):
        simulation = simulation_with_total_counts(
            self.simulation.to_dict(),
            under_count=9,
            over_count=7,
            push_count=0,
        )
        context = starter_guardrail_context(
            home_risk=0.50,
            away_risk=0.25,
        )
        context["priority_guardrails"].update(
            {
                "weak_under_edge_ceiling": 0.0625,
                "late_bullpen_tail_risk_threshold": 0.50,
            }
        )

        result = translate_thresholds(
            simulation,
            {"full_game_total": 8.0},
            priority_context=context,
        )

        self.assertIn(
            {
                "kind": "total",
                "segment": "full_game",
                "direction": "under",
                "line": 8.0,
                "reason": "weak_under_late_bullpen_tail_risk",
            },
            result["priority_blocks"],
        )

    def test_marginal_under_below_tail_threshold_remains_eligible(self):
        simulation = simulation_with_total_counts(
            self.simulation.to_dict(),
            under_count=9,
            over_count=7,
            push_count=0,
        )
        context = starter_guardrail_context(
            home_risk=math.nextafter(0.50, 0.0),
            away_risk=math.nextafter(0.50, 0.0),
        )
        context["priority_guardrails"].update(
            {
                "weak_under_edge_ceiling": 0.0625,
                "late_bullpen_tail_risk_threshold": 0.50,
            }
        )

        result = translate_thresholds(
            simulation,
            {"full_game_total": 8.0},
            priority_context=context,
        )

        self.assertNotIn(
            "weak_under_late_bullpen_tail_risk",
            {block["reason"] for block in result["priority_blocks"]},
        )

    def test_under_immediately_above_weak_edge_is_strong(self):
        policy = priority_guardrail_policy()
        policy["weak_under_edge_ceiling"] = 0.0625
        products = {
            "full_game_total": {
                "line": 8.0,
                "probabilities": {
                    "under": math.nextafter(0.5625, 1.0),
                    "over": 0.4375,
                    "push": 0.0,
                },
            }
        }
        tail_risk = starter_guardrail_context(
            home_risk=0.50,
            away_risk=0.25,
        )["bullpen_tail_risk"]

        block = market_module._weak_under_bullpen_conflict(
            products,
            policy,
            {"home": 0.50, "away": 0.50},
            tail_risk,
        )

        self.assertIsNone(block)

    def test_strong_under_remains_eligible_despite_late_tail_risk(self):
        simulation = simulation_with_under_probability(
            self.simulation.to_dict(), 56
        )
        context = starter_guardrail_context(
            home_risk=0.90,
            away_risk=0.10,
        )

        result = translate_thresholds(
            simulation,
            {"full_game_total": 8.5},
            priority_context=context,
        )

        self.assertNotIn(
            "weak_under_late_bullpen_tail_risk",
            {block["reason"] for block in result["priority_blocks"]},
        )

    def test_low_bullpen_confidence_reason_precedes_tail_risk_without_duplicate(self):
        simulation = simulation_with_under_probability(
            self.simulation.to_dict(), 55
        )
        context = starter_guardrail_context(
            home_risk=0.90,
            away_risk=0.10,
            home_confidence=0.19,
        )

        result = translate_thresholds(
            simulation,
            {"full_game_total": 8.5},
            priority_context=context,
        )

        weak_under_blocks = [
            block
            for block in result["priority_blocks"]
            if block["reason"].startswith("weak_under_")
        ]
        self.assertEqual(
            weak_under_blocks,
            [
                {
                    "kind": "total",
                    "segment": "full_game",
                    "direction": "under",
                    "line": 8.5,
                    "reason": "weak_under_low_bullpen_confidence",
                }
            ],
        )

    def test_starter_survival_context_rejects_malformed_contract_values(self):
        valid = starter_guardrail_context()["starter_survival"]
        invalid_cases = []

        missing_side = copy.deepcopy(valid)
        del missing_side["away"]
        invalid_cases.append(missing_side)

        wrong_fields = copy.deepcopy(valid)
        wrong_fields["home"]["extra"] = 1.0
        invalid_cases.append(wrong_fields)

        for field, values in (
            ("expected_outs", (True, "15", math.nan, math.inf, -0.1, 27.1)),
            ("exit_before_5", (True, "0.4", math.nan, math.inf, -0.1, 1.1)),
            ("uncertainty", (True, "0.4", math.nan, math.inf, -0.1)),
        ):
            for value in values:
                malformed = copy.deepcopy(valid)
                malformed["home"][field] = value
                invalid_cases.append(malformed)

        for malformed in invalid_cases:
            with self.subTest(malformed=malformed):
                context = starter_guardrail_context()
                context["starter_survival"] = malformed
                with self.assertRaises(MarketThresholdError):
                    translate_thresholds(
                        self.simulation,
                        {"full_game_total": 8.5},
                        priority_context=context,
                    )

    def test_bullpen_tail_risk_context_rejects_malformed_contract_values(self):
        valid = starter_guardrail_context()["bullpen_tail_risk"]
        invalid_cases = []

        missing_side = copy.deepcopy(valid)
        del missing_side["away"]
        invalid_cases.append(missing_side)

        wrong_fields = copy.deepcopy(valid)
        wrong_fields["home"]["extra"] = 1.0
        invalid_cases.append(wrong_fields)

        for field in ("risk", "variance_weight", "effective_sigma"):
            for value in (True, "0.4", math.nan, math.inf, -0.1, 1.1):
                malformed = copy.deepcopy(valid)
                malformed["home"][field] = value
                invalid_cases.append(malformed)

        mismatched_sigma = copy.deepcopy(valid)
        mismatched_sigma["home"]["effective_sigma"] = 0.091
        invalid_cases.append(mismatched_sigma)

        for malformed in invalid_cases:
            with self.subTest(malformed=malformed):
                context = starter_guardrail_context()
                context["bullpen_tail_risk"] = malformed
                with self.assertRaises(MarketThresholdError):
                    translate_thresholds(
                        self.simulation,
                        {"full_game_total": 8.5},
                        priority_context=context,
                    )

    def test_legacy_priority_context_without_new_evidence_remains_neutral(self):
        result = self.translate_legacy(
            {"side": {"team_id": "LG"}},
            {
                "priority_guardrails": legacy_priority_guardrail_policy(),
                "bullpen_confidence": {"home": 0.50, "away": 0.50},
            },
            priority_policy={
                "calibration_status": "calibrated",
                "minimum_no_tie_probability": 0.51,
                "minimum_win_probability_gap": 0.01,
                "require_v1_v2_direction_agreement": False,
            },
        )

        self.assertNotIn(
            "starter_survival_uncertainty_gate",
            {block["reason"] for block in result["priority_blocks"]},
        )
        self.assertNotIn(
            "weak_under_late_bullpen_tail_risk",
            {block["reason"] for block in result["priority_blocks"]},
        )

    def test_current_policy_requires_both_current_evidence_contracts(self):
        valid = starter_guardrail_context()
        cases = (
            {},
            {"starter_survival": valid["starter_survival"]},
            {"bullpen_tail_risk": valid["bullpen_tail_risk"]},
        )

        for evidence in cases:
            with self.subTest(evidence=tuple(evidence)):
                context = {
                    "priority_guardrails": priority_guardrail_policy(),
                    **copy.deepcopy(evidence),
                }
                with self.assertRaisesRegex(
                    MarketThresholdError,
                    "current priority guardrail context",
                ):
                    translate_thresholds(
                        self.simulation,
                        {"full_game_total": 8.5},
                        priority_context=context,
                    )

    def test_guardrail_evidence_without_policy_fails_closed_on_every_public_path(self):
        current = starter_guardrail_context()
        evidence_rows = {
            "starter_survival": current["starter_survival"],
            "bullpen_tail_risk": current["bullpen_tail_risk"],
            "bullpen_confidence": current["bullpen_confidence"],
            "starter_sample": {
                "home": {"outs": 18, "pitch_mix_opportunities": 80},
                "away": {"outs": 180, "pitch_mix_opportunities": 900},
            },
            "run_conversion_gate": {
                "home": {"supported": True},
                "away": {"supported": False},
            },
            "starter_collapse": {"home": 0.10, "away": 0.40},
        }
        paths = (
            (
                "product",
                lambda context: translate_thresholds(
                    self.simulation,
                    {"full_game_total": 8.5},
                    priority_context=context,
                ),
            ),
            (
                "no product",
                lambda context: translate_thresholds(
                    self.simulation,
                    {},
                    priority_context=context,
                ),
            ),
            (
                "no thresholds",
                lambda context: run_projection(
                    self.pregame,
                    self.fitted,
                    None,
                    priority_context=context,
                ),
            ),
        )

        for evidence_key, evidence in evidence_rows.items():
            for path, invoke in paths:
                with self.subTest(evidence_key=evidence_key, path=path):
                    with self.assertRaisesRegex(
                        MarketThresholdError, "requires priority_guardrails"
                    ):
                        invoke({evidence_key: copy.deepcopy(evidence)})

    def test_absent_guardrail_fields_remain_neutral_on_every_public_path(self):
        neutral_context = {"v1_v2_direction_agreement": True}

        product = translate_thresholds(
            self.simulation,
            {"full_game_total": 8.5},
            priority_context=neutral_context,
        )
        no_product = translate_thresholds(
            self.simulation,
            {},
            priority_context=neutral_context,
        )
        no_threshold = run_projection(
            self.pregame,
            self.fitted,
            None,
            priority_context=neutral_context,
        )

        self.assertIn("full_game_total", product["products"])
        self.assertEqual(no_product["status"], "unavailable")
        self.assertEqual(no_threshold.market_evaluation["status"], "unavailable")

    def test_no_product_translation_rejects_invalid_priority_context_contracts(self):
        current = starter_guardrail_context()
        mismatched_tail = copy.deepcopy(current)
        mismatched_tail["bullpen_tail_risk"]["home"]["effective_sigma"] = 0.091
        cases = (
            (
                "current evidence missing",
                {},
                {"priority_guardrails": priority_guardrail_policy()},
                "current priority guardrail context",
            ),
            (
                "legacy mixed with starter evidence",
                {"thresholds": {"unsupported_product": 8.5}},
                {
                    "priority_guardrails": legacy_priority_guardrail_policy(),
                    "starter_survival": current["starter_survival"],
                },
                "legacy priority guardrail policy",
            ),
            (
                "tail formula mismatch",
                {"unsupported_product": {"line": 8.5}},
                mismatched_tail,
                "effective sigma contradicts",
            ),
        )

        for label, thresholds, context, message in cases:
            with self.subTest(label=label):
                with self.assertRaisesRegex(MarketThresholdError, message):
                    translate_thresholds(
                        self.simulation,
                        thresholds,
                        priority_context=context,
                    )

    def test_no_product_translation_preserves_valid_unavailable_market(self):
        unavailable_products = {
            "full_game_side": "moneyline_threshold_missing",
            "full_game_handicap": "full_game_handicap_threshold_missing",
            "first_five_handicap": "first_five_handicap_threshold_missing",
            "full_game_total": "full_game_total_threshold_missing",
            "first_five_total": "first_five_total_threshold_missing",
        }
        expected = {
            "status": "unavailable",
            "products": {},
            "priorities": [],
            "priority_blocks": [],
            "unavailable_products": unavailable_products,
            "data_quality": ["no_supported_threshold_products"],
        }
        cases = (
            (
                "legacy",
                {},
                {"priority_guardrails": legacy_priority_guardrail_policy()},
            ),
            (
                "current",
                {"thresholds": {"unsupported_product": 8.5}},
                starter_guardrail_context(),
            ),
        )

        for label, thresholds, context in cases:
            with self.subTest(label=label):
                self.assertEqual(
                    translate_thresholds(
                        self.simulation,
                        thresholds,
                        priority_context=context,
                    ),
                    expected,
                )

    def test_legacy_policy_preserves_weak_under_low_confidence_gate(self):
        result = self.translate_legacy(
            {"full_game_total": 6.5},
            {
                "priority_guardrails": legacy_priority_guardrail_policy(),
                "bullpen_confidence": {"home": 0.15, "away": 0.25},
            },
        )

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

    def test_legacy_policy_preserves_newcomer_sample_gate(self):
        result = self.translate_legacy(
            {"side": {"team_id": "LG"}},
            {
                "priority_guardrails": legacy_priority_guardrail_policy(),
                "starter_sample": {
                    "home": {"outs": 18, "pitch_mix_opportunities": 80},
                    "away": {"outs": 180, "pitch_mix_opportunities": 900},
                },
            },
        )

        newcomer_blocks = {
            (block["kind"], block["segment"], block.get("team_id"))
            for block in result["priority_blocks"]
            if block["reason"] == "newcomer_starter_sample_gate"
        }
        self.assertEqual(
            newcomer_blocks,
            {
                ("side", "full_game", "LG"),
                ("side", "first_five", "LG"),
            },
        )

    def test_public_legacy_block_recomputation_matches_market_producer(self):
        context = {
            "priority_guardrails": legacy_priority_guardrail_policy(),
            "bullpen_confidence": {"home": 0.15, "away": 0.25},
            "starter_sample": {
                "home": {"outs": 18, "pitch_mix_opportunities": 80},
                "away": {"outs": 180, "pitch_mix_opportunities": 900},
            },
        }
        evaluation = self.complete_legacy_evaluation(
            {
                "side": {"team_id": "LG"},
                "full_game_total": 6.5,
            },
            context,
        )
        expected = tuple(
            block
            for block in evaluation["priority_blocks"]
            if block["reason"]
            in {
                "weak_under_low_bullpen_confidence",
                "newcomer_starter_sample_gate",
            }
        )

        self.assertTrue(
            hasattr(
                market_module,
                "recompute_legacy_integrated_priority_blocks",
            ),
            "public legacy block recomputation helper is missing",
        )
        recomputed = market_module.recompute_legacy_integrated_priority_blocks(
            evaluation,
            self.simulation.to_dict(),
            context,
        )

        self.assertEqual(recomputed, expected)

    def test_public_side_selection_accepts_only_the_producer_team(self):
        cases = (
            (
                "adjacent home",
                {"home": 0.450001, "away": 0.450000, "tie": 0.099999},
                "LG",
                "DOO",
            ),
            (
                "adjacent away",
                {"home": 0.450000, "away": 0.450001, "tie": 0.099999},
                "DOO",
                "LG",
            ),
            (
                "exact tie",
                {"home": 0.45, "away": 0.45, "tie": 0.10},
                "LG",
                "DOO",
            ),
        )
        for label, probabilities, selected_team, opposite_team in cases:
            with self.subTest(label=label):
                market, simulation, context = (
                    self._complete_public_side_evaluation(probabilities)
                )
                expected_block = {
                    "kind": "side",
                    "team_id": selected_team,
                    "reason": "side_priority_policy_missing",
                }

                self.assertEqual(
                    market["products"]["full_game_side"]["probabilities"],
                    probabilities,
                )
                self.assertEqual(market["priority_blocks"], [expected_block])
                try:
                    validated = (
                        market_module.validated_integrated_market_evaluation(
                            market, simulation, context
                        )
                    )
                except MarketThresholdError as error:
                    self.fail(f"producer side selection was rejected: {error}")
                self.assertEqual(validated, ())

                forged = copy.deepcopy(market)
                forged["priority_blocks"][0]["team_id"] = opposite_team
                with self.assertRaisesRegex(
                    MarketThresholdError,
                    "side priority block contradicts",
                ):
                    market_module.validated_integrated_market_evaluation(
                        forged, simulation, context
                    )

    def test_integrated_market_rejects_total_from_a_different_projection(self):
        simulation = self.simulation.to_dict()
        simulation["score_summary"]["full_game_total"] = {
            "mean": 8.42473013790017,
            "stddev": 1.0,
        }
        context = {
            "priority_guardrails": legacy_priority_guardrail_policy(),
            "bullpen_confidence": {"home": 0.15, "away": 0.25},
        }
        evaluation = self.complete_legacy_evaluation(
            {
                "side": {"team_id": "LG"},
                "full_game_total": 8.5,
            },
            context,
        )
        evaluation = translate_thresholds(
            simulation,
            evaluation["threshold_snapshot"],
            priority_context=context,
        )
        snapshot = market_module.normalize_thresholds(
            {"side": {"team_id": "LG"}, "full_game_total": 8.5}
        )
        evaluation["threshold_snapshot"] = {
            "side": {"team_id": "LG"},
            "full_game_total": 8.5,
        }
        evaluation["provenance"] = dict(snapshot.provenance)
        forged_projection = copy.deepcopy(simulation)
        forged_projection["score_summary"]["full_game_total"] = {
            "mean": 12.0,
            "stddev": 2.0,
        }

        self.assertEqual(
            evaluation["products"]["full_game_total"]["probabilities"],
            {"under": 0.53, "over": 0.47, "push": 0.0},
        )
        self.assertIn(
            {
                "kind": "total",
                "segment": "full_game",
                "direction": "under",
                "line": 8.5,
                "reason": "weak_under_low_bullpen_confidence",
            },
            evaluation["priority_blocks"],
        )
        with self.assertRaisesRegex(
            MarketThresholdError,
            "products contradict.*projection",
        ):
            market_module.validated_integrated_market_evaluation(
                evaluation,
                forged_projection,
                context,
            )

    def test_integrated_market_binds_every_public_product_to_projection(self):
        context = {
            "priority_guardrails": legacy_priority_guardrail_policy()
        }
        thresholds_by_product = {
            "full_game_side": {
                "side": {"team_id": "LG"},
                "full_game_total": 8.5,
            },
            "full_game_total": {
                "side": {"team_id": "LG"},
                "full_game_total": 8.5,
            },
            "first_five_total": {
                "side": {"team_id": "LG"},
                "first_five_total": 4.5,
            },
            "full_game_handicap": {
                "full_game_total": 8.5,
                "full_game_handicap": {
                    "team_id": "LG",
                    "line": -1.5,
                },
            },
            "first_five_handicap": {
                "full_game_total": 8.5,
                "first_five_handicap": {
                    "team_id": "LG",
                    "line": -1.5,
                },
            },
        }
        for product_name, thresholds in thresholds_by_product.items():
            with self.subTest(product=product_name):
                evaluation = self.complete_legacy_evaluation(
                    thresholds, context
                )
                product = evaluation["products"][product_name]
                if product_name == "full_game_side":
                    product["probabilities"] = {
                        "home": 0.45,
                        "away": 0.45,
                        "tie": 0.10,
                    }
                    product["conditional_probabilities"] = {
                        "home": 0.5,
                        "away": 0.5,
                    }
                elif product_name.endswith("_total"):
                    product["probabilities"] = {
                        "under": 0.54,
                        "over": 0.46,
                        "push": 0.0,
                    }
                else:
                    product["probabilities"] = {
                        "cover": 0.4,
                        "no_cover": 0.6,
                    }
                    product["displayed_selection"] = {
                        "team_id": "DOO",
                        "line": 1.5,
                        "selection_probability": 0.6,
                    }
                    if product_name == "full_game_handicap":
                        evaluation["priorities"] = [
                            {
                                "kind": "handicap",
                                "team_id": "DOO",
                                "line": 1.5,
                                "probability": 0.6,
                            }
                        ]

                with self.assertRaisesRegex(
                    MarketThresholdError,
                    "products contradict.*projection",
                ):
                    market_module.validated_integrated_market_evaluation(
                        evaluation,
                        self.simulation.to_dict(),
                        context,
                    )

    def test_integrated_market_rejects_lossy_draw_payload(self):
        simulation = self.simulation.to_dict()
        simulation["draw_count"] = 10000
        simulation["draws"] = [
            {
                "first_home": 3,
                "first_away": 1,
                "full_home": 5,
                "full_away": 3,
            },
            {
                "first_home": 1,
                "full_home": 3,
                "full_away": 5,
            },
        ]
        context = {
            "priority_guardrails": legacy_priority_guardrail_policy(),
            "starter_sample": {
                "home": {"outs": 18, "pitch_mix_opportunities": 80},
                "away": {"outs": 180, "pitch_mix_opportunities": 900},
            },
        }
        thresholds = {
            "side": {"team_id": "LG"},
            "full_game_total": 8.5,
        }
        evaluation = translate_thresholds(
            simulation,
            thresholds,
            priority_context=context,
        )
        snapshot = market_module.normalize_thresholds(thresholds)
        evaluation["threshold_snapshot"] = copy.deepcopy(thresholds)
        evaluation["provenance"] = dict(snapshot.provenance)

        self.assertIn(
            {
                "kind": "side",
                "segment": "full_game",
                "team_id": "LG",
                "reason": "newcomer_starter_sample_gate",
            },
            evaluation["priority_blocks"],
        )
        self.assertIn(
            {
                "kind": "total",
                "segment": "full_game",
                "direction": "under",
                "line": 8.5,
                "reason": "newcomer_starter_sample_gate",
            },
            evaluation["priority_blocks"],
        )
        with self.assertRaisesRegex(
            MarketThresholdError,
            "projection draw payload",
        ):
            market_module.validated_integrated_market_evaluation(
                evaluation,
                simulation,
                context,
            )

    def test_integrated_market_rejects_missing_total_spread(self):
        simulation = self.simulation.to_dict()
        simulation["score_summary"]["full_game_total"] = {"mean": 8.0}
        context = {
            "priority_guardrails": legacy_priority_guardrail_policy(),
            "starter_sample": {
                "home": {"outs": 180, "pitch_mix_opportunities": 900},
                "away": {"outs": 18, "pitch_mix_opportunities": 80},
            },
        }
        thresholds = {
            "side": {"team_id": "LG"},
            "full_game_total": 8.5,
        }
        evaluation = translate_thresholds(
            simulation,
            thresholds,
            priority_context=context,
        )
        snapshot = market_module.normalize_thresholds(thresholds)
        evaluation["threshold_snapshot"] = copy.deepcopy(thresholds)
        evaluation["provenance"] = dict(snapshot.provenance)

        self.assertEqual(
            evaluation["products"]["full_game_total"]["probabilities"],
            {"under": 1.0, "over": 0.0, "push": 0.0},
        )
        self.assertIn(
            {
                "kind": "total",
                "segment": "full_game",
                "direction": "under",
                "line": 8.5,
                "reason": "newcomer_starter_sample_gate",
            },
            evaluation["priority_blocks"],
        )
        with self.assertRaisesRegex(
            MarketThresholdError,
            "projection full_game_total summary",
        ):
            market_module.validated_integrated_market_evaluation(
                evaluation,
                simulation,
                context,
            )

    def test_integrated_market_rejects_malformed_consumed_summaries(self):
        context = {
            "priority_guardrails": legacy_priority_guardrail_policy()
        }
        cases = (
            (
                "side winner",
                {"side": {"team_id": "LG"}, "full_game_total": 8.5},
                lambda projection: projection.__setitem__(
                    "winner_summary",
                    {
                        "home_win_probability": 0.5,
                        "away_win_probability": 0.5,
                    },
                ),
                "projection winner summary",
            ),
            (
                "full handicap spread",
                {
                    "full_game_total": 8.5,
                    "full_game_handicap": {
                        "team_id": "LG",
                        "line": -1.5,
                    },
                },
                lambda projection: projection.__setitem__(
                    "margin_summary", {"mean": 1.0}
                ),
                "projection margin summary",
            ),
            (
                "first handicap spread",
                {
                    "full_game_total": 8.5,
                    "first_five_handicap": {
                        "team_id": "LG",
                        "line": -1.5,
                    },
                },
                lambda projection: projection["first_five"].__setitem__(
                    "home", {"mean": 2.0}
                ),
                "projection first_five home summary",
            ),
        )
        for label, thresholds, mutate, message in cases:
            with self.subTest(label=label):
                evaluation = self.complete_legacy_evaluation(
                    thresholds, context
                )
                projection = self.simulation.to_dict()
                mutate(projection)

                with self.assertRaisesRegex(
                    MarketThresholdError,
                    message,
                ):
                    market_module.validated_integrated_market_evaluation(
                        evaluation,
                        projection,
                        context,
                    )

    def test_integrated_market_rejects_draw_summary_contradiction(self):
        simulation = self.simulation.to_dict()
        simulation["draw_count"] = 10000
        simulation["draws"] = [
            *((3, 1, 5, 3) for _ in range(5000)),
            *((1, 3, 3, 5) for _ in range(5000)),
        ]
        simulation["draw_hash"] = canonical_draw_hash(simulation["draws"])
        thresholds = {
            "side": {"team_id": "LG"},
            "full_game_total": 8.5,
        }
        context = {
            "priority_guardrails": legacy_priority_guardrail_policy()
        }
        evaluation = translate_thresholds(
            simulation,
            thresholds,
            priority_context=context,
        )
        snapshot = market_module.normalize_thresholds(thresholds)
        evaluation["threshold_snapshot"] = copy.deepcopy(thresholds)
        evaluation["provenance"] = dict(snapshot.provenance)

        with self.assertRaisesRegex(
            MarketThresholdError,
            "draw rows contradict projection winner summary",
        ):
            market_module.validated_integrated_market_evaluation(
                evaluation,
                simulation,
                context,
            )

    def test_integrated_market_rejects_invalid_draw_contract_shapes(self):
        thresholds = {
            "side": {"team_id": "LG"},
            "full_game_total": 8.5,
        }
        context = {
            "priority_guardrails": legacy_priority_guardrail_policy()
        }
        evaluation = self.complete_legacy_evaluation(thresholds, context)
        valid_row = (3, 1, 5, 3)
        cases = (
            (
                "ambiguous aliases",
                {"draws": [valid_row], "draw_records": [valid_row]},
            ),
            ("non-sequence", {"draws": {"row": valid_row}}),
            ("oversized tuple", {"draws": [(3, 1, 5, 3, 9)]}),
            ("boolean score", {"draws": [(True, 1, 5, 3)]}),
            ("fractional score", {"draws": [(3, 1.5, 5, 3)]}),
            ("negative score", {"draws": [(3, 1, -1, 3)]}),
            ("nonfinite score", {"draws": [(3, 1, float("inf"), 3)]}),
            (
                "count mismatch",
                {
                    "draw_count": 10000,
                    "draws": [valid_row],
                    "draw_hash": canonical_draw_hash([valid_row]),
                },
            ),
        )
        for label, update in cases:
            with self.subTest(label=label):
                projection = self.simulation.to_dict()
                projection.update(update)

                with self.assertRaisesRegex(
                    MarketThresholdError,
                    "projection draw",
                ):
                    market_module.validated_integrated_market_evaluation(
                        evaluation,
                        projection,
                        context,
                    )

    def test_integrated_market_accepts_each_lossless_draw_row_form(self):
        flat_pair = [
            {
                "first_home": 3,
                "first_away": 1,
                "full_home": 5,
                "full_away": 3,
            },
            {
                "first_home": 1,
                "first_away": 3,
                "full_home": 3,
                "full_away": 5,
            },
        ]
        flat_rows = flat_pair * 5000
        nested_rows = [
            {
                "first_five": {
                    "home": row["first_home"],
                    "away": row["first_away"],
                },
                "full_game": {
                    "home": row["full_home"],
                    "away": row["full_away"],
                },
            }
            for row in flat_rows
        ]
        tuple_rows = [
            (
                row["first_home"],
                row["first_away"],
                row["full_home"],
                row["full_away"],
            )
            for row in flat_rows
        ]
        context = {
            "priority_guardrails": legacy_priority_guardrail_policy()
        }
        thresholds = {
            "side": {"team_id": "LG"},
            "full_game_total": 8.5,
        }
        for label, alias, rows in (
            ("flat mapping", "draws", flat_rows),
            ("nested mapping", "draw_records", nested_rows),
            ("four-item tuple", "simulated_draws", tuple_rows),
        ):
            with self.subTest(label=label):
                projection = self.simulation.to_dict()
                projection["draw_count"] = 10000
                projection[alias] = rows
                projection["draw_hash"] = canonical_draw_hash(rows)
                projection["winner_summary"] = {
                    "home_win_probability": 0.5,
                    "away_win_probability": 0.5,
                    "tie_probability": 0.0,
                }
                for segment in ("full_game", "first_five"):
                    projection[segment]["home_win_probability"] = 0.5
                    projection[segment]["away_win_probability"] = 0.5
                    projection[segment]["tie_probability"] = 0.0
                projection["score_summary"]["full_game_total"] = {
                    "mean": 8.0,
                    "stddev": 0.0,
                }
                evaluation = translate_thresholds(
                    projection,
                    thresholds,
                    priority_context=context,
                )
                snapshot = market_module.normalize_thresholds(thresholds)
                evaluation["threshold_snapshot"] = copy.deepcopy(thresholds)
                evaluation["provenance"] = dict(snapshot.provenance)

                validated = (
                    market_module.validated_integrated_market_evaluation(
                        evaluation,
                        projection,
                        context,
                    )
                )

                self.assertEqual(validated, ())

    def test_integrated_market_rejects_impossible_cumulative_draw_scores(self):
        rows = [(3, 1, 2, 1)] * 10000
        projection = self.simulation.to_dict()
        projection["draw_count"] = len(rows)
        projection["draws"] = rows
        projection["draw_hash"] = canonical_draw_hash(rows)
        projection["winner_summary"] = {
            "home_win_probability": 1.0,
            "away_win_probability": 0.0,
            "tie_probability": 0.0,
        }
        for segment in ("full_game", "first_five"):
            projection[segment].update(
                {
                    "home_win_probability": 1.0,
                    "away_win_probability": 0.0,
                    "tie_probability": 0.0,
                }
            )
        projection["score_summary"]["full_game_total"] = {
            "mean": 3.0,
            "stddev": 0.0,
        }
        context = {
            "priority_guardrails": legacy_priority_guardrail_policy()
        }
        thresholds = {
            "side": {"team_id": projection["full_game"]["home_team"]},
            "full_game_total": 8.5,
        }
        evaluation = translate_thresholds(
            projection,
            thresholds,
            priority_context=context,
        )
        snapshot = market_module.normalize_thresholds(thresholds)
        evaluation["threshold_snapshot"] = copy.deepcopy(thresholds)
        evaluation["provenance"] = dict(snapshot.provenance)

        with self.assertRaisesRegex(
            MarketThresholdError,
            "full-game scores.*first-five scores",
        ):
            market_module.validated_integrated_market_evaluation(
                evaluation,
                projection,
                context,
            )

    def test_integrated_market_rejects_draw_arithmetic_overflow(self):
        context = {
            "priority_guardrails": legacy_priority_guardrail_policy()
        }
        evaluation = self.complete_legacy_evaluation(
            {
                "side": {"team_id": "LG"},
                "full_game_total": 8.5,
            },
            context,
        )
        projection = self.simulation.to_dict()
        rows = [(0, 0, 10**400, 10**400)] * 10000
        projection["draw_count"] = len(rows)
        projection["draws"] = rows
        projection["draw_hash"] = canonical_draw_hash(rows)
        projection["winner_summary"] = {
            "home_win_probability": 0.0,
            "away_win_probability": 0.0,
            "tie_probability": 1.0,
        }
        for segment in ("full_game", "first_five"):
            projection[segment].update(
                {
                    "home_win_probability": 0.0,
                    "away_win_probability": 0.0,
                    "tie_probability": 1.0,
                }
            )
        projection["score_summary"]["full_game_total"] = {
            "mean": 0.0,
            "stddev": 0.0,
        }

        with self.assertRaisesRegex(
            MarketThresholdError,
            "draw arithmetic",
        ):
            market_module.validated_integrated_market_evaluation(
                evaluation,
                projection,
                context,
            )

    def test_integrated_market_rejects_expected_product_arithmetic_overflow(self):
        projection = self.simulation.to_dict()
        rows = [(0, 0, 10**400, 10**400)] * 10000
        projection["draw_count"] = len(rows)
        projection["draws"] = rows
        projection["draw_hash"] = canonical_draw_hash(rows)
        projection["winner_summary"] = {
            "home_win_probability": 0.0,
            "away_win_probability": 0.0,
            "tie_probability": 1.0,
        }
        for segment in ("full_game", "first_five"):
            projection[segment].update(
                {
                    "home_win_probability": 0.0,
                    "away_win_probability": 0.0,
                    "tie_probability": 1.0,
                }
            )
        projection["margin_summary"] = {
            "mean": 0.0,
            "percentiles": {"p10": 0.0, "p90": 0.0},
        }
        home_team = projection["full_game"]["home_team"]
        thresholds = {
            "side": {"team_id": home_team},
            "full_game_handicap": {
                "team_id": home_team,
                "line": -1.5,
            },
        }
        context = {
            "priority_guardrails": legacy_priority_guardrail_policy()
        }
        evaluation = translate_thresholds(
            projection,
            thresholds,
            priority_context=context,
        )
        snapshot = market_module.normalize_thresholds(thresholds)
        evaluation["threshold_snapshot"] = copy.deepcopy(thresholds)
        evaluation["provenance"] = dict(snapshot.provenance)

        with self.assertRaisesRegex(
            MarketThresholdError,
            "expected-product arithmetic",
        ):
            market_module.validated_integrated_market_evaluation(
                evaluation,
                projection,
                context,
            )

    def test_integrated_market_requires_exact_draw_derived_summaries(self):
        evaluation, projection, context = (
            self.complete_all_product_draw_evaluation()
        )

        validated = market_module.validated_integrated_market_evaluation(
            evaluation,
            projection,
            context,
        )

        self.assertEqual(validated, ())

        cases = (
            (
                "winner probability",
                ("winner_summary", "home_win_probability"),
                0.4999996,
            ),
            (
                "full-game probability",
                ("full_game", "away_win_probability"),
                0.5000004,
            ),
            (
                "first-five tie reversal home",
                ("first_five", "home_win_probability"),
                0.4999996,
            ),
            (
                "first-five tie reversal away",
                ("first_five", "away_win_probability"),
                0.5000004,
            ),
            (
                "full-game total mean",
                ("score_summary", "full_game_total", "mean"),
                8.0000004,
            ),
            (
                "first-five total spread",
                ("score_summary", "first_five_total", "stddev"),
                0.0000004,
            ),
            (
                "margin mean",
                ("margin_summary", "mean"),
                0.0000004,
            ),
            (
                "margin percentile",
                ("margin_summary", "percentiles", "p10"),
                -1.9999996,
            ),
            (
                "first-five home mean",
                ("first_five", "home", "mean"),
                2.0000004,
            ),
            (
                "first-five away spread",
                ("first_five", "away", "stddev"),
                1.0000004,
            ),
        )
        for label, path, value in cases:
            with self.subTest(label=label):
                hidden = copy.deepcopy(projection)
                target = hidden
                for key in path[:-1]:
                    target = target[key]
                target[path[-1]] = value

                with self.assertRaisesRegex(
                    MarketThresholdError,
                    "draw rows contradict projection",
                ):
                    market_module.validated_integrated_market_evaluation(
                        evaluation,
                        hidden,
                        context,
                    )

    def test_integrated_market_accepts_exact_producer_total_mean_float(self):
        full_home = [4] * 6247 + [3] * 3753
        full_away = [3] * 7254 + [2] * 2746
        rows = [
            (0, 0, home, away)
            for home, away in zip(full_home, full_away)
        ]
        projection = self.simulation.to_dict()
        projection["draw_count"] = len(rows)
        projection["draws"] = rows
        projection["draw_hash"] = canonical_draw_hash(rows)
        projection["winner_summary"] = {
            "home_win_probability": 0.8993,
            "away_win_probability": 0.0,
            "tie_probability": 0.1007,
        }
        projection["full_game"].update(
            {
                "home_win_probability": 0.8993,
                "away_win_probability": 0.0,
                "tie_probability": 0.1007,
            }
        )
        projection["first_five"].update(
            {
                "home_win_probability": 0.0,
                "away_win_probability": 0.0,
                "tie_probability": 1.0,
            }
        )
        home_summary = simulation_module._score_summary(full_home)
        away_summary = simulation_module._score_summary(full_away)
        total_summary = simulation_module._score_summary(
            [home + away for home, away in zip(full_home, full_away)]
        )
        total_summary["mean"] = (
            home_summary["mean"] + away_summary["mean"]
        )
        self.assertEqual(
            repr(total_summary["mean"]),
            "6.350099999999999",
        )
        projection["score_summary"].update(
            {
                "home": home_summary,
                "away": away_summary,
                "full_game_total": total_summary,
            }
        )
        thresholds = {
            "side": {
                "team_id": projection["full_game"]["home_team"]
            },
            "full_game_total": 8.5,
        }
        context = {
            "priority_guardrails": legacy_priority_guardrail_policy()
        }
        evaluation = translate_thresholds(
            projection,
            thresholds,
            priority_context=context,
        )
        snapshot = market_module.normalize_thresholds(thresholds)
        evaluation["threshold_snapshot"] = copy.deepcopy(thresholds)
        evaluation["provenance"] = dict(snapshot.provenance)

        try:
            validated = market_module.validated_integrated_market_evaluation(
                evaluation,
                projection,
                context,
            )
        except MarketThresholdError as error:
            self.fail(f"valid producer total mean was rejected: {error}")

        self.assertEqual(validated, ())

    def test_integrated_market_requires_canonical_draw_hash(self):
        rows = [(3, 1, 5, 3)] * 10000
        context = {
            "priority_guardrails": legacy_priority_guardrail_policy()
        }
        thresholds = {
            "side": {"team_id": "LG"},
            "full_game_total": 8.5,
        }
        base = self.simulation.to_dict()
        base["draw_count"] = len(rows)
        base["draws"] = rows
        base["winner_summary"] = {
            "home_win_probability": 1.0,
            "away_win_probability": 0.0,
            "tie_probability": 0.0,
        }
        for segment in ("full_game", "first_five"):
            base[segment]["home_win_probability"] = 1.0
            base[segment]["away_win_probability"] = 0.0
            base[segment]["tie_probability"] = 0.0
        base["score_summary"]["full_game_total"] = {
            "mean": 8.0,
            "stddev": 0.0,
        }
        cases = (
            ("missing", None),
            ("uppercase", canonical_draw_hash(rows).upper()),
            ("prefixed", "sha256:" + canonical_draw_hash(rows)),
            ("boolean", True),
            ("mismatch", "0" * 64),
        )
        for label, draw_hash in cases:
            with self.subTest(label=label):
                projection = copy.deepcopy(base)
                if draw_hash is None:
                    projection.pop("draw_hash", None)
                else:
                    projection["draw_hash"] = draw_hash
                evaluation = translate_thresholds(
                    projection,
                    thresholds,
                    priority_context=context,
                )
                snapshot = market_module.normalize_thresholds(thresholds)
                evaluation["threshold_snapshot"] = copy.deepcopy(thresholds)
                evaluation["provenance"] = dict(snapshot.provenance)

                with self.assertRaisesRegex(
                    MarketThresholdError,
                    "projection draw_hash",
                ):
                    market_module.validated_integrated_market_evaluation(
                        evaluation,
                        projection,
                        context,
                    )

    def test_integrated_market_treats_falsy_draw_aliases_as_no_payload(self):
        context = {
            "priority_guardrails": legacy_priority_guardrail_policy()
        }
        thresholds = {
            "side": {"team_id": "LG"},
            "full_game_total": 8.5,
        }
        evaluation = self.complete_legacy_evaluation(thresholds, context)
        for label, empty in (
            ("empty list", []),
            ("empty tuple", ()),
            ("none", None),
            ("empty mapping", {}),
        ):
            with self.subTest(label=label):
                projection = self.simulation.to_dict()
                projection["draws"] = empty

                validated = (
                    market_module.validated_integrated_market_evaluation(
                        evaluation,
                        projection,
                        context,
                    )
                )

                self.assertEqual(validated, ())

    def test_integrated_market_rejects_draw_count_below_model_minimum(self):
        context = {
            "priority_guardrails": legacy_priority_guardrail_policy()
        }
        evaluation = self.complete_legacy_evaluation(
            {
                "side": {"team_id": "LG"},
                "full_game_total": 8.5,
            },
            context,
        )
        for draw_count in (True, 10000.0, 0, 9999):
            with self.subTest(draw_count=draw_count):
                projection = self.simulation.to_dict()
                projection["draw_count"] = draw_count

                with self.assertRaisesRegex(
                    MarketThresholdError,
                    "projection draw_count",
                ):
                    market_module.validated_integrated_market_evaluation(
                        evaluation,
                        projection,
                        context,
                    )

    def test_integrated_market_allows_draw_count_without_payload(self):
        projection = self.simulation.to_dict()
        self.assertEqual(projection["draw_count"], 10000)
        self.assertFalse(
            set(projection).intersection(
                {"draws", "draw_records", "simulated_draws"}
            )
        )
        context = {
            "priority_guardrails": legacy_priority_guardrail_policy()
        }
        evaluation = self.complete_legacy_evaluation(
            {
                "side": {"team_id": "LG"},
                "full_game_total": 8.5,
            },
            context,
        )

        validated = market_module.validated_integrated_market_evaluation(
            evaluation,
            projection,
            context,
        )

        self.assertEqual(validated, ())

    def _complete_public_side_evaluation(self, probabilities):
        simulation = self.simulation.to_dict()
        simulation["winner_summary"] = {
            "home_win_probability": probabilities["home"],
            "away_win_probability": probabilities["away"],
            "tie_probability": probabilities["tie"],
        }
        thresholds = {
            "side": {"team_id": "LG"},
            "full_game_total": 8.5,
        }
        context = {
            "priority_guardrails": legacy_priority_guardrail_policy()
        }
        market = translate_thresholds(
            simulation,
            thresholds,
            priority_context=context,
        )
        snapshot = market_module.normalize_thresholds(thresholds)
        market["threshold_snapshot"] = copy.deepcopy(thresholds)
        market["provenance"] = dict(snapshot.provenance)
        return market, simulation, context

    def test_public_legacy_recomputation_requires_ordered_segment_participants(self):
        context = {
            "priority_guardrails": legacy_priority_guardrail_policy(),
            "bullpen_confidence": {"home": 0.15, "away": 0.25},
        }
        evaluation = self.complete_legacy_evaluation(
            {
                "side": {"team_id": "LG"},
                "full_game_total": 8.5,
            },
            context,
        )
        cases = {
            "swapped": {"home_team": "DOO", "away_team": "LG"},
            "mismatched": {"home_team": "LG", "away_team": "THIRD"},
        }
        for label, participants in cases.items():
            with self.subTest(label=label):
                projection = self.simulation.to_dict()
                projection["first_five"].update(participants)

                with self.assertRaisesRegex(
                    MarketThresholdError,
                    "ordered participants",
                ):
                    market_module.recompute_legacy_integrated_priority_blocks(
                        evaluation,
                        projection,
                        context,
                    )

    def test_public_legacy_recomputation_rejects_contradictory_handicap_display(self):
        context = {
            "priority_guardrails": legacy_priority_guardrail_policy(),
            "bullpen_confidence": {"home": 0.15, "away": 0.25},
        }
        evaluation = self.complete_legacy_evaluation(
            {
                "full_game_total": 6.5,
                "full_game_handicap": {
                    "team_id": "LG",
                    "line": -1.5,
                },
            },
            context,
        )
        handicap = evaluation["products"]["full_game_handicap"]
        handicap["probabilities"] = {"cover": 0.40, "no_cover": 0.60}
        handicap["displayed_selection"] = {
            "team_id": handicap["team_id"],
            "line": -float(handicap["line"]),
            "selection_probability": 0.60,
        }

        with self.assertRaisesRegex(
            MarketThresholdError,
            "displayed selection",
        ):
            market_module.recompute_legacy_integrated_priority_blocks(
                evaluation,
                self.simulation.to_dict(),
                context,
            )

    def test_public_handicap_display_resolves_rounded_probability_tie(self):
        cases = (
            (0.4999996, "away", "DOO", 1.5),
            (0.5000006, "home", "LG", -1.5),
        )
        for target_cover, small_side, team_id, displayed_line in cases:
            with self.subTest(target_cover=target_cover):
                simulation = self.simulation.to_dict()
                simulation["margin_summary"] = {
                    "mean": 1.5
                    - NormalDist().inv_cdf(1.0 - target_cover),
                    "stddev": 1.0,
                }
                other_side = "away" if small_side == "home" else "home"
                context = {
                    "priority_guardrails": legacy_priority_guardrail_policy(),
                    "starter_sample": {
                        small_side: {
                            "outs": 18,
                            "pitch_mix_opportunities": 80,
                        },
                        other_side: {
                            "outs": 180,
                            "pitch_mix_opportunities": 900,
                        },
                    },
                }
                thresholds = {
                    "full_game_total": 8.5,
                    "full_game_handicap": {
                        "team_id": "LG",
                        "line": -1.5,
                    },
                }
                evaluation = translate_thresholds(
                    simulation,
                    thresholds,
                    priority_context=context,
                )
                snapshot = market_module.normalize_thresholds(thresholds)
                evaluation["threshold_snapshot"] = copy.deepcopy(thresholds)
                evaluation["provenance"] = dict(snapshot.provenance)

                recomputed = (
                    market_module.recompute_legacy_integrated_priority_blocks(
                        evaluation,
                        simulation,
                        context,
                    )
                )

                self.assertIn(
                    {
                        "kind": "handicap",
                        "segment": "full_game",
                        "team_id": team_id,
                        "line": displayed_line,
                        "reason": "newcomer_starter_sample_gate",
                    },
                    recomputed,
                )

    def test_public_weak_under_recomputation_rejects_rounded_boundary(self):
        context = {
            "priority_guardrails": legacy_priority_guardrail_policy(),
            "bullpen_confidence": {"home": 0.15, "away": 0.25},
        }
        expected = {
            "kind": "total",
            "segment": "full_game",
            "direction": "under",
            "line": 8.5,
            "reason": "weak_under_low_bullpen_confidence",
        }
        cases = (
            ("rounded upper boundary", 0.5500004, False),
            ("exact tie", 0.5, False),
            ("inside upper boundary", 0.5499994, True),
            ("directional", 0.5000006, True),
        )
        for label, target_under, should_block in cases:
            with self.subTest(label=label):
                simulation = self.simulation.to_dict()
                simulation["score_summary"]["full_game_total"] = {
                    "mean": 8.5 - NormalDist().inv_cdf(target_under),
                    "stddev": 1.0,
                }
                thresholds = {
                    "side": {"team_id": "LG"},
                    "full_game_total": 8.5,
                }
                evaluation = translate_thresholds(
                    simulation,
                    thresholds,
                    priority_context=context,
                )
                snapshot = market_module.normalize_thresholds(thresholds)
                evaluation["threshold_snapshot"] = copy.deepcopy(thresholds)
                evaluation["provenance"] = dict(snapshot.provenance)

                recomputed = (
                    market_module.recompute_legacy_integrated_priority_blocks(
                        evaluation,
                        simulation,
                        context,
                    )
                )

                if should_block:
                    self.assertIn(expected, recomputed)
                else:
                    self.assertNotIn(expected, recomputed)

    def test_public_legacy_recomputation_binds_handicap_to_projection_teams(self):
        context = {
            "priority_guardrails": legacy_priority_guardrail_policy(),
            "bullpen_confidence": {"home": 0.15, "away": 0.25},
        }
        evaluation = self.complete_legacy_evaluation(
            {
                "full_game_total": 6.5,
                "full_game_handicap": {
                    "team_id": "LG",
                    "line": -1.5,
                },
            },
            context,
        )
        handicap = evaluation["products"]["full_game_handicap"]
        handicap["probabilities"] = {"cover": 0.40, "no_cover": 0.60}
        handicap["displayed_selection"] = {
            "team_id": "THIRD",
            "line": -float(handicap["line"]),
            "selection_probability": 0.60,
        }

        with self.assertRaisesRegex(
            MarketThresholdError,
            "projection participants",
        ):
            market_module.recompute_legacy_integrated_priority_blocks(
                evaluation,
                self.simulation.to_dict(),
                context,
            )

    def test_legacy_policy_rejects_current_only_evidence(self):
        current = starter_guardrail_context()
        for evidence_key in ("starter_survival", "bullpen_tail_risk"):
            with self.subTest(evidence_key=evidence_key):
                context = {
                    "priority_guardrails": legacy_priority_guardrail_policy(),
                    evidence_key: copy.deepcopy(current[evidence_key]),
                }
                with self.assertRaisesRegex(
                    MarketThresholdError,
                    "legacy priority guardrail policy cannot use current-only evidence",
                ):
                    translate_thresholds(
                        self.simulation,
                        {"full_game_total": 8.5},
                        priority_context=context,
                    )

    def test_priority_guardrail_context_parses_exact_legacy_policy(self):
        policy = legacy_priority_guardrail_policy()

        try:
            parsed = market_module._priority_guardrail_context(
                {"priority_guardrails": policy}
            )
        except MarketThresholdError as error:
            self.fail(f"approved legacy policy was rejected: {error}")
        self.assertEqual(
            parsed,
            policy,
        )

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

    def test_priority_guardrail_context_rejects_unapproved_field_sets(self):
        missing_legacy_field = legacy_priority_guardrail_policy()
        del missing_legacy_field["newcomer_max_outs"]
        extra_legacy_field = legacy_priority_guardrail_policy()
        extra_legacy_field["unexpected"] = 1
        missing_current_field = priority_guardrail_policy()
        del missing_current_field["starter_uncertainty_threshold"]

        for policy in (
            missing_legacy_field,
            extra_legacy_field,
            missing_current_field,
        ):
            with self.subTest(policy=policy):
                with self.assertRaises(MarketThresholdError):
                    market_module._priority_guardrail_context(
                        {"priority_guardrails": policy}
                    )

    def test_priority_guardrail_policy_and_confidence_values_are_strict(self):
        policy_cases = (
            ("minimum_bullpen_confidence", True),
            ("minimum_bullpen_confidence", "0.2"),
            ("minimum_bullpen_confidence", -0.01),
            ("minimum_bullpen_confidence", 1.01),
            ("weak_under_edge_ceiling", 0.0),
            ("weak_under_edge_ceiling", 0.251),
            ("newcomer_max_outs", 45.0),
            ("newcomer_max_pitch_mix_opportunities", -1),
            ("starter_survival_minimum_edge", float("nan")),
            ("starter_uncertainty_threshold", 4.01),
            ("full_game_bullpen_tail_advantage", "0.1"),
            ("late_bullpen_tail_risk_threshold", 1.01),
        )
        for field, value in policy_cases:
            with self.subTest(field=field, value=value):
                context = starter_guardrail_context()
                context["priority_guardrails"][field] = value
                with self.assertRaises(MarketThresholdError):
                    translate_thresholds(
                        self.simulation,
                        {"full_game_total": 8.5},
                        priority_context=context,
                    )

        for side, value in (
            ("home", True),
            ("home", "0.5"),
            ("home", float("inf")),
            ("away", -0.01),
            ("away", 1.01),
        ):
            with self.subTest(side=side, value=value):
                context = starter_guardrail_context()
                context["bullpen_confidence"][side] = value
                with self.assertRaises(MarketThresholdError):
                    translate_thresholds(
                        self.simulation,
                        {"full_game_total": 8.5},
                        priority_context=context,
                    )

    def test_handicap_threshold_team_must_be_home_or_away_for_each_segment(self):
        for product in ("full_game_handicap", "first_five_handicap"):
            with self.subTest(product=product):
                with self.assertRaisesRegex(
                    MarketThresholdError, "handicap threshold team"
                ):
                    translate_thresholds(
                        self.simulation,
                        {product: {"team_id": "THIRD", "line": -1.5}},
                    )

    def test_handicap_requires_canonical_team_and_real_segment_participants(self):
        cases = (
            ("threshold whitespace", "threshold_whitespace", "LG"),
            ("missing segment", "missing_segment", "HOME"),
            ("empty segment", "empty_segment", "HOME"),
            ("missing home participant", "missing_home", "DOO"),
            ("missing away participant", "missing_away", "LG"),
            ("empty home participant", "empty_home", "DOO"),
            ("empty away participant", "empty_away", "LG"),
            ("duplicate participants", "duplicate", "LG"),
        )
        for product, segment_name in (
            ("full_game_handicap", "full_game"),
            ("first_five_handicap", "first_five"),
        ):
            for label, mutation, team_id in cases:
                with self.subTest(product=product, case=label):
                    simulation = self.simulation.to_dict()
                    if mutation == "threshold_whitespace":
                        team_id = f" {team_id} "
                    elif mutation == "missing_segment":
                        del simulation[segment_name]
                    elif mutation == "empty_segment":
                        simulation[segment_name] = {}
                    elif mutation == "missing_home":
                        del simulation[segment_name]["home_team"]
                    elif mutation == "missing_away":
                        del simulation[segment_name]["away_team"]
                    elif mutation == "empty_home":
                        simulation[segment_name]["home_team"] = ""
                    elif mutation == "empty_away":
                        simulation[segment_name]["away_team"] = ""
                    elif mutation == "duplicate":
                        simulation[segment_name]["away_team"] = "LG"

                    with self.assertRaisesRegex(MarketThresholdError, "handicap"):
                        translate_thresholds(
                            simulation,
                            {product: {"team_id": team_id, "line": -1.5}},
                        )

    def test_handicap_team_ids_must_be_canonical_stable_ids(self):
        invalid_ids = (
            ("non-string", 7),
            ("internal space", "LG Twins"),
            ("internal tab", "LG\tTwins"),
            ("internal newline", "LG\nTwins"),
            ("leading punctuation", ".LG"),
            ("trailing punctuation", "LG-"),
            ("overlength", "L" * 129),
        )
        for product, segment_name in (
            ("full_game_handicap", "full_game"),
            ("first_five_handicap", "first_five"),
        ):
            for label, invalid_id in invalid_ids:
                for target in ("threshold_team_id", "home_team", "away_team"):
                    with self.subTest(
                        product=product, case=label, target=target
                    ):
                        simulation = self.simulation.to_dict()
                        if target == "threshold_team_id":
                            simulation[segment_name]["home_team"] = invalid_id
                            team_id = invalid_id
                        elif target == "home_team":
                            simulation[segment_name]["home_team"] = invalid_id
                            team_id = simulation[segment_name]["away_team"]
                        else:
                            simulation[segment_name]["away_team"] = invalid_id
                            team_id = simulation[segment_name]["home_team"]

                        with self.assertRaisesRegex(
                            MarketThresholdError, "StableId"
                        ):
                            translate_thresholds(
                                simulation,
                                {product: {"team_id": team_id, "line": -1.5}},
                            )

    def test_handicap_team_ids_allow_canonical_colons(self):
        for product, segment_name in (
            ("full_game_handicap", "full_game"),
            ("first_five_handicap", "first_five"),
        ):
            with self.subTest(product=product):
                simulation = self.simulation.to_dict()
                simulation[segment_name]["home_team"] = "KBO:LG"

                result = translate_thresholds(
                    simulation,
                    {product: {"team_id": "KBO:LG", "line": -1.5}},
                )

                self.assertEqual(result["products"][product]["team_id"], "KBO:LG")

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
                "priority_guardrails": legacy_priority_guardrail_policy(),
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
            "priority_guardrails": legacy_priority_guardrail_policy(),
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
                "priority_guardrails": legacy_priority_guardrail_policy(),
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

    def test_run_projection_no_threshold_rejects_invalid_priority_context_contracts(self):
        current = starter_guardrail_context()
        mismatched_tail = copy.deepcopy(current)
        mismatched_tail["bullpen_tail_risk"]["home"]["effective_sigma"] = 0.091
        cases = (
            (
                "current evidence missing",
                None,
                {"priority_guardrails": priority_guardrail_policy()},
                "current priority guardrail context",
            ),
            (
                "legacy mixed with starter evidence",
                {},
                {
                    "priority_guardrails": legacy_priority_guardrail_policy(),
                    "starter_survival": current["starter_survival"],
                },
                "legacy priority guardrail policy",
            ),
            (
                "tail formula mismatch",
                {"thresholds": {"unsupported_product": 8.5}},
                mismatched_tail,
                "effective sigma contradicts",
            ),
        )

        for label, thresholds, context, message in cases:
            with self.subTest(label=label):
                with self.assertRaisesRegex(MarketThresholdError, message):
                    run_projection(
                        self.pregame,
                        self.fitted,
                        thresholds,
                        priority_context=context,
                    )

    def test_run_projection_no_threshold_preserves_valid_unavailable_market(self):
        expected = {
            "status": "unavailable",
            "products": {},
            "priorities": [],
            "priority_blocks": [],
            "unavailable_products": {
                "full_game_side": "moneyline_threshold_missing",
                "full_game_handicap": "full_game_handicap_threshold_missing",
                "first_five_handicap": "first_five_handicap_threshold_missing",
                "full_game_total": "full_game_total_threshold_missing",
                "first_five_total": "first_five_total_threshold_missing",
            },
            "data_quality": ["thresholds_unavailable"],
        }
        cases = (
            (
                "legacy",
                None,
                {"priority_guardrails": legacy_priority_guardrail_policy()},
            ),
            (
                "current",
                {"thresholds": {"unsupported_product": 8.5}},
                starter_guardrail_context(),
            ),
        )

        for label, thresholds, context in cases:
            with self.subTest(label=label):
                result = run_projection(
                    self.pregame,
                    self.fitted,
                    thresholds,
                    priority_context=context,
                )
                self.assertEqual(result.market_evaluation, expected)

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
