import copy
from collections.abc import Mapping
import json
import math
from pathlib import Path
import unittest
from unittest.mock import patch

from analysis_tools.model_v2.comparison import ComparisonError, compare_v1_v2
from analysis_tools.model_v2.market import run_projection, translate_thresholds
from analysis_tools.model_v2.simulation import simulate_game
from tests.model_v2.live_test_support import v1_pick, v2_projection
from tests.model_v2.test_calibration_acceptance import (
    _live_hash,
    _module as _acceptance_module,
    _seal,
    acceptance_manifest,
    approval_manifest,
    expected_lineage,
    v2_game_artifact,
)


ROOT = Path(__file__).parents[1]
SIMULATION_FIXTURE = ROOT / "fixtures" / "model_v2" / "simulation_input.json"
FITTED_FIXTURE = ROOT / "fixtures" / "model_v2" / "fitted_model.json"


class HostileMapping(Mapping):
    def __getitem__(self, key):
        raise RuntimeError("hostile mapping")

    def __iter__(self):
        return iter(("hostile",))

    def __len__(self):
        return 1


class HostileFloat(float):
    def __float__(self):
        raise RuntimeError("hostile float conversion")


class HostileProductKey:
    def __str__(self):
        raise RuntimeError("hostile product key conversion")


class ProductKeySubclass(str):
    pass


def full_projection():
    value = v2_projection(home=0.60, away=0.30, tie=0.10)
    value.update(
        {
            "home_expected_runs": 4.6,
            "away_expected_runs": 3.8,
            "first_five": {
                "home_team": "HOME",
                "away_team": "AWAY",
                "home_win_probability": 0.48,
                "away_win_probability": 0.42,
                "tie_probability": 0.10,
                "home": {"mean": 2.6},
                "away": {"mean": 2.1},
            },
            "products": {
                "side": {"selection": "HOME", "probability": 2.0 / 3.0},
                "total": {
                    "selection": "UNDER",
                    "line": 8.5,
                    "probabilities": {"under": 0.57, "over": 0.39, "push": 0.04},
                },
                "handicap": {
                    "selection": "HOME",
                    "line": -1.5,
                    "probability": 0.54,
                },
                "first_five_total": {
                    "line": 4.5,
                    "probabilities": {"under": 0.44, "over": 0.51, "push": 0.05},
                },
            },
        }
    )
    return value


class ComparisonTest(unittest.TestCase):
    def test_full_v2_game_requires_authoritative_reader_lineage(self):
        with self.assertRaisesRegex(ComparisonError, "authoritative current"):
            compare_v1_v2(None, v2_game_artifact())

    def test_full_v2_game_uses_embedded_verified_lifecycle_proof(self):
        artifact = v2_game_artifact()
        projection = full_projection()
        artifact["baseball_projection"] = projection
        artifact["baseball_hash"] = _live_hash(projection)
        artifact["simulation_hash"] = artifact["baseball_hash"]
        artifact["market_evaluation"] = {"status": "partial"}

        compared = compare_v1_v2(
            None,
            artifact,
            expected_calibration_lineage=expected_lineage(),
            calibration_max_age_days=30,
        )

        self.assertEqual(
            compared["products"]["full_game_side"]["selection"], "HOME 승"
        )

    def test_verified_shadow_lifecycle_alone_clears_first_five_quarantine(self):
        acceptance = acceptance_manifest()
        lifecycle = _acceptance_module(self).resolve_calibration_lifecycle(
            acceptance=acceptance,
            approval=approval_manifest(acceptance["sha256"]),
            expected=expected_lineage(),
        )
        projection = full_projection()
        projection["calibration_lifecycle"] = lifecycle

        compared = compare_v1_v2(
            None,
            projection,
            expected_calibration_lineage=expected_lineage(),
            calibration_scheduled_first_pitch=(
                "2026-07-21T18:30:00+09:00"
            ),
            calibration_max_age_days=30,
        )

        self.assertNotIn(
            "first_five_total_calibration_pending",
            compared["products"]["first_five_total"]["limitations"],
        )
        self.assertNotIn(
            "first_five_total",
            {
                row["product"]
                for row in compared["integrated_priority_blocks"]
                if row["reason"] == "first_five_total_calibration_pending"
            },
        )

    def test_raw_v2_lifecycle_requires_authoritative_temporal_policy(self):
        acceptance = acceptance_manifest()
        acceptance["created_at"] = "2020-01-01T17:00:00+09:00"
        _seal(acceptance)
        approval = approval_manifest(acceptance["sha256"])
        approval["created_at"] = "2020-01-01T17:10:00+09:00"
        _seal(approval)
        lifecycle = _acceptance_module(self).resolve_calibration_lifecycle(
            acceptance=acceptance,
            approval=approval,
            expected=expected_lineage(),
        )
        projection = full_projection()
        projection["calibration_lifecycle"] = lifecycle

        with self.assertRaisesRegex(ComparisonError, "temporal|authoritative"):
            compare_v1_v2(
                None,
                projection,
                expected_calibration_lineage=expected_lineage(),
            )

    def test_side_probability_is_for_the_displayed_selection(self):
        compared = compare_v1_v2(
            None,
            v2_projection(home=0.471, away=0.451, tie=0.078),
        )

        side = compared["products"]["full_game_side"]
        self.assertEqual(side["selection"], "HOME 승")
        self.assertAlmostEqual(
            side["selection_probability"],
            0.471 / (0.471 + 0.451),
        )
        self.assertEqual(
            side["probability_basis"],
            "무승부 제외 표시 선택지 적중확률",
        )
        self.assertEqual(
            side["raw_probabilities"],
            {"home": 0.471, "away": 0.451, "tie": 0.078},
        )
        self.assertEqual(compared["authority"]["production"], "unavailable")
        self.assertEqual(compared["authority"]["diagnostic"], "V2")

    def test_accepts_existing_six_decimal_probability_rounding(self):
        compared = compare_v1_v2(
            None,
            v2_projection(home=0.333333, away=0.333333, tie=0.333333),
        )

        side = compared["products"]["full_game_side"]
        self.assertEqual(
            side["raw_probabilities"],
            {"home": 0.333333, "away": 0.333333, "tie": 0.333333},
        )
        self.assertEqual(side["selection_probability"], 0.5)

    def test_probability_total_tolerance_is_symmetric_at_boundary(self):
        for tie in (0.199998, 0.200002):
            with self.subTest(tie=tie):
                side = compare_v1_v2(
                    None,
                    v2_projection(home=0.4, away=0.4, tie=tie),
                )["products"]["full_game_side"]
                self.assertTrue(side["available"])
                self.assertEqual(side["raw_probabilities"]["tie"], tie)

    def test_probability_total_tolerance_rejects_both_outside_boundaries(self):
        for tie in (0.1999979, 0.2000021):
            with self.subTest(tie=tie):
                with self.assertRaisesRegex(
                    ComparisonError,
                    r"^v2 probabilities must sum to 1$",
                ):
                    compare_v1_v2(
                        None,
                        v2_projection(home=0.4, away=0.4, tie=tie),
                    )

    def test_v1_keeps_final_priority_when_v2_disagrees(self):
        compared = compare_v1_v2(
            v1_pick(side="AWAY"),
            v2_projection(home=0.60, away=0.30, tie=0.10),
        )

        self.assertEqual(compared["authority"]["production"], "V1")
        self.assertEqual(
            compared["v1_final_priority"][0]["selection"],
            "AWAY 승",
        )
        self.assertEqual(compared["agreements"]["full_game_side"], "disagree")

    def test_projects_full_products_and_first_five_contract(self):
        compared = compare_v1_v2(None, full_projection())

        self.assertEqual(
            compared["products"]["full_game_total"]["selection"],
            "8.5 언더",
        )
        self.assertEqual(
            compared["products"]["full_game_total"]["push_probability"],
            0.04,
        )
        self.assertEqual(
            compared["products"]["full_game_handicap"]["selection"],
            "HOME -1.5",
        )
        self.assertIn(
            "5이닝",
            compared["products"]["first_five_side"]["selection"],
        )
        self.assertEqual(
            compared["products"]["first_five_total"]["selection"],
            "4.5 오버",
        )
        self.assertEqual(
            compared["expected_scores"],
            {
                "full_game": {"home": 4.6, "away": 3.8},
                "first_five": {"home": 2.6, "away": 2.1},
            },
        )

    def test_first_five_quarantine_preserves_public_product_and_diagnostic_rank(self):
        projection = full_projection()
        before = copy.deepcopy(projection["products"]["first_five_total"])

        compared = compare_v1_v2(
            {
                "game_id": "20260721-AWAY-HOME-01",
                "away_team_id": "AWAY",
                "home_team_id": "HOME",
                "categorical": {
                    "totals": {"first_five": "over"},
                    "priority_scores": [],
                },
            },
            projection,
        )

        product = compared["products"]["first_five_total"]
        self.assertEqual(projection["products"]["first_five_total"], before)
        self.assertEqual(product["selection"], "4.5 오버")
        self.assertEqual(product["selection_probability"], 0.51)
        self.assertIn(
            "first_five_total_calibration_pending", product["limitations"]
        )
        self.assertIn(
            "first_five_total",
            [row["product"] for row in compared["v2_diagnostic_priority"]],
        )
        self.assertIn(
            {
                "product": "first_five_total",
                "reason": "first_five_total_calibration_pending",
            },
            compared["integrated_priority_blocks"],
        )

    def test_unrounded_handicap_display_and_block_stay_aligned_end_to_end(self):
        pregame = json.loads(SIMULATION_FIXTURE.read_text(encoding="utf-8"))
        simulation = simulate_game(pregame).to_dict()
        priority_context = {
            "priority_guardrails": {
                "minimum_bullpen_confidence": 0.20,
                "weak_under_edge_ceiling": 0.05,
                "newcomer_max_outs": 45,
                "newcomer_max_pitch_mix_opportunities": 200,
                "starter_survival_minimum_edge": 0.08,
                "starter_uncertainty_threshold": 0.35,
                "full_game_bullpen_tail_advantage": 0.10,
                "late_bullpen_tail_risk_threshold": 0.35,
            },
            "starter_survival": {
                "home": {
                    "expected_outs": 15.0,
                    "exit_before_5": 0.20,
                    "uncertainty": 0.50,
                },
                "away": {
                    "expected_outs": 15.0,
                    "exit_before_5": 0.40,
                    "uncertainty": 0.10,
                },
            },
            "bullpen_tail_risk": {
                "home": {
                    "risk": 0.30,
                    "variance_weight": 0.45,
                    "effective_sigma": 0.135,
                },
                "away": {
                    "risk": 0.30,
                    "variance_weight": 0.45,
                    "effective_sigma": 0.135,
                },
            },
            "bullpen_confidence": {"home": 0.50, "away": 0.50},
        }

        with patch(
            "analysis_tools.model_v2.market._normal_tail",
            return_value=0.4999996,
        ):
            market = translate_thresholds(
                simulation,
                {"full_game_handicap": {"team_id": "LG", "line": -1.5}},
                priority_context=priority_context,
            )
        compared = compare_v1_v2(
            None,
            {
                "baseball_projection": simulation,
                "market_evaluation": market,
            },
        )

        market_handicap = market["products"]["full_game_handicap"]
        self.assertEqual(
            market_handicap["displayed_selection"],
            {
                "team_id": "DOO",
                "line": 1.5,
                "selection_probability": 0.5000004,
            },
        )
        self.assertIn(
            {
                "kind": "handicap",
                "segment": "full_game",
                "team_id": "DOO",
                "line": 1.5,
                "reason": "starter_survival_uncertainty_gate",
            },
            market["priority_blocks"],
        )
        self.assertNotIn("_decision_probabilities", json.dumps(market))
        handicap = compared["products"]["full_game_handicap"]
        self.assertEqual(handicap["selection"], "DOO +1.5")
        self.assertEqual(handicap["team_id"], "DOO")
        self.assertEqual(handicap["line"], 1.5)
        self.assertEqual(handicap["selection_probability"], 0.5000004)
        self.assertIn(
            "starter_survival_uncertainty_gate",
            handicap["limitations"],
        )

    def test_flipped_conversion_block_priority_and_comparison_team_stay_aligned(self):
        pregame = json.loads(SIMULATION_FIXTURE.read_text(encoding="utf-8"))
        simulation = simulate_game(pregame).to_dict()

        with patch(
            "analysis_tools.model_v2.market._normal_tail",
            return_value=0.4,
        ):
            market = translate_thresholds(
                simulation,
                {"full_game_handicap": {"team_id": "LG", "line": -1.5}},
                priority_context={
                    "priority_guardrails": {
                        "minimum_bullpen_confidence": 0.20,
                        "weak_under_edge_ceiling": 0.05,
                        "newcomer_max_outs": 45,
                        "newcomer_max_pitch_mix_opportunities": 200,
                    },
                    "run_conversion_gate": {
                        "home": {"supported": True},
                        "away": {"supported": False},
                    }
                },
            )
        compared = compare_v1_v2(
            None,
            {
                "baseball_projection": simulation,
                "market_evaluation": market,
            },
        )

        displayed = market["products"]["full_game_handicap"][
            "displayed_selection"
        ]
        block = next(
            row
            for row in market["priority_blocks"]
            if row["reason"] == "run_conversion_gate_failed"
            and row["kind"] == "handicap"
        )
        market_priority = next(
            row for row in market["priorities"] if row["kind"] == "handicap"
        )
        comparison = compared["products"]["full_game_handicap"]

        self.assertEqual(displayed["team_id"], "DOO")
        self.assertEqual(displayed["line"], 1.5)
        self.assertEqual(block["team_id"], displayed["team_id"])
        self.assertEqual(block["line"], displayed["line"])
        self.assertEqual(market_priority["team_id"], displayed["team_id"])
        self.assertEqual(market_priority["line"], displayed["line"])
        self.assertEqual(comparison["team_id"], displayed["team_id"])
        self.assertEqual(comparison["line"], displayed["line"])
        self.assertIn("run_conversion_gate_failed", comparison["limitations"])
        self.assertNotIn(
            "full_game_handicap",
            {row["product"] for row in compared["v2_diagnostic_priority"]},
        )

    def test_explicit_handicap_display_contract_is_strict_and_coherent(self):
        valid = {
            "selection": "HOME",
            "line": -1.5,
            "probabilities": {"cover": 0.6, "no_cover": 0.4},
            "displayed_selection": {
                "team_id": "HOME",
                "line": -1.5,
                "selection_probability": 0.6,
            },
        }
        invalid_selections = (
            {"team_id": "HOME", "line": -1.5},
            {
                "team_id": "HOME",
                "line": -1.5,
                "selection_probability": 0.6,
                "extra": 1,
            },
            {
                "team_id": "THIRD",
                "line": -1.5,
                "selection_probability": 0.6,
            },
            {
                "team_id": "AWAY",
                "line": -1.5,
                "selection_probability": 0.6,
            },
            {
                "team_id": "HOME",
                "line": 1.5,
                "selection_probability": 0.6,
            },
            {
                "team_id": "HOME",
                "line": -1.5,
                "selection_probability": 0.49,
            },
            {
                "team_id": "HOME",
                "line": -1.5,
                "selection_probability": math.nan,
            },
            {
                "team_id": "HOME",
                "line": -1.5,
                "selection_probability": True,
            },
            {
                "team_id": "HOME",
                "line": -1.5,
                "selection_probability": 0.59,
            },
            {
                "team_id": "AWAY",
                "line": 1.5,
                "selection_probability": 0.6,
            },
        )

        for displayed_selection in invalid_selections:
            with self.subTest(displayed_selection=displayed_selection):
                projection = full_projection()
                projection["products"]["handicap"] = {
                    **valid,
                    "displayed_selection": displayed_selection,
                }
                with self.assertRaises(ComparisonError):
                    compare_v1_v2(None, projection)

        projection = full_projection()
        projection["products"]["handicap"] = {
            **valid,
            "probabilities": {"cover": 0.6, "no_cover": 0.400001},
        }
        with self.assertRaises(ComparisonError):
            compare_v1_v2(None, projection)

    def test_legacy_handicap_without_display_contract_uses_probabilities(self):
        projection = full_projection()
        projection["products"]["handicap"] = {
            "selection": "HOME",
            "line": -1.5,
            "probabilities": {"cover": 0.4, "no_cover": 0.6},
        }

        handicap = compare_v1_v2(None, projection)["products"][
            "full_game_handicap"
        ]

        self.assertEqual(handicap["selection"], "AWAY +1.5")
        self.assertEqual(handicap["selection_probability"], 0.6)

    def test_projection_result_shape_and_priority_blocks_are_visible(self):
        projection = {
            "baseball_projection": {
                "full_game": {"home_team": "LG", "away_team": "DOO"},
                "first_five": {
                    "home_team": "LG",
                    "away_team": "DOO",
                    "home_win_probability": 0.55,
                    "away_win_probability": 0.35,
                    "tie_probability": 0.10,
                    "home": {"mean": 2.5},
                    "away": {"mean": 2.0},
                },
                "winner_summary": {
                    "home_team": "LG",
                    "away_team": "DOO",
                    "home_win_probability": 0.58,
                    "away_win_probability": 0.32,
                    "tie_probability": 0.10,
                },
                "score_summary": {"home": {"mean": 4.4}, "away": {"mean": 3.7}},
            },
            "market_evaluation": {
                "status": "available",
                "products": {
                    "full_game_side": {
                        "available": True,
                        "home_team": "LG",
                        "away_team": "DOO",
                        "probabilities": {"home": 0.58, "away": 0.32, "tie": 0.10},
                    },
                    "full_game_total": {
                        "available": True,
                        "line": 8.5,
                        "probabilities": {"under": 0.52, "over": 0.48, "push": 0.0},
                    },
                },
                "priority_blocks": [
                    {"kind": "side", "team_id": "LG", "reason": "side_priority_calibration_pending"}
                ],
                "priorities": [],
            },
            "provenance": {"prices": {"LG": 1.40, "DOO": 3.20}},
        }

        compared = compare_v1_v2(None, projection)

        side = compared["products"]["full_game_side"]
        self.assertIn("side_priority_calibration_pending", side["limitations"])
        diagnostic_products = [
            row["product"] for row in compared["v2_diagnostic_priority"]
        ]
        self.assertNotIn("full_game_side", diagnostic_products)
        self.assertIn("full_game_total", diagnostic_products)

    def test_priority_blocks_route_only_exact_supported_segments(self):
        projection = full_projection()
        projection["market_evaluation"] = {
            "status": "available",
            "priority_blocks": [
                {
                    "kind": "side",
                    "segment": "full_game",
                    "reason": "full_side_block",
                },
                {
                    "kind": "total",
                    "segment": "first_five",
                    "reason": "first_five_total_block",
                },
            ],
        }

        compared = compare_v1_v2(None, projection)

        self.assertIn(
            "full_side_block",
            compared["products"]["full_game_side"]["limitations"],
        )
        self.assertNotIn(
            "full_side_block",
            compared["products"]["first_five_side"]["limitations"],
        )
        self.assertIn(
            "first_five_total_block",
            compared["products"]["first_five_total"]["limitations"],
        )
        self.assertNotIn(
            "first_five_total_block",
            compared["products"]["full_game_total"]["limitations"],
        )

    def test_first_five_quarantine_reason_does_not_exempt_full_game_total(self):
        projection = full_projection()
        projection["market_evaluation"] = {
            "status": "available",
            "priority_blocks": [
                {
                    "product": "full_game_total",
                    "reason": "first_five_total_calibration_pending",
                }
            ],
        }

        compared = compare_v1_v2(None, projection)

        self.assertIn(
            "first_five_total_calibration_pending",
            compared["products"]["full_game_total"]["limitations"],
        )
        self.assertNotIn(
            "full_game_total",
            {row["product"] for row in compared["v2_diagnostic_priority"]},
        )
        self.assertIn(
            "first_five_total",
            {row["product"] for row in compared["v2_diagnostic_priority"]},
        )

    def test_priority_blocks_reject_unknown_or_unsupported_segments(self):
        cases = (
            {"kind": "side", "segment": "first5"},
            {"kind": "side", "segment": None},
            {"kind": "side", "segment": 5},
            {"kind": "handicap", "segment": "first_five"},
        )
        for block in cases:
            with self.subTest(block=block):
                projection = full_projection()
                projection["market_evaluation"] = {
                    "status": "available",
                    "priority_blocks": [
                        {**block, "reason": "must_not_misroute"}
                    ],
                }
                with self.assertRaises(ComparisonError):
                    compare_v1_v2(None, projection)

    def test_opposite_side_and_handicap_keep_only_higher_probability(self):
        projection = full_projection()
        projection["products"]["handicap"] = {
            "selection": "AWAY",
            "line": 1.5,
            "probability": 0.54,
        }

        compared = compare_v1_v2(None, projection)

        full_game_exposures = [
            row
            for row in compared["v2_diagnostic_priority"]
            if row["product"] in {"full_game_side", "full_game_handicap"}
        ]
        self.assertEqual(
            [row["product"] for row in full_game_exposures],
            ["full_game_side"],
        )
        self.assertIn(
            "first_five_side",
            [row["product"] for row in compared["v2_diagnostic_priority"]],
        )
        self.assertIn(
            "opposite_side_conflict",
            compared["products"]["full_game_handicap"]["limitations"],
        )
        self.assertIn(
            "full_game_total",
            [row["product"] for row in compared["v2_diagnostic_priority"]],
        )

    def test_same_team_side_and_handicap_can_both_remain(self):
        compared = compare_v1_v2(None, full_projection())

        exposures = [
            row["product"]
            for row in compared["v2_diagnostic_priority"]
            if row["kind"] in {"side", "handicap"}
        ]
        self.assertIn("full_game_side", exposures)
        self.assertIn("full_game_handicap", exposures)

    def test_first_five_opposition_does_not_remove_full_game_handicap(self):
        projection = full_projection()
        projection["first_five"].update(
            {
                "home_win_probability": 0.20,
                "away_win_probability": 0.70,
                "tie_probability": 0.10,
            }
        )

        compared = compare_v1_v2(None, projection)

        diagnostic_products = {
            row["product"] for row in compared["v2_diagnostic_priority"]
        }
        self.assertIn("full_game_side", diagnostic_products)
        self.assertIn("full_game_handicap", diagnostic_products)
        self.assertNotIn(
            "opposite_side_conflict",
            compared["products"]["full_game_handicap"]["limitations"],
        )

    def test_no_decisive_probability_only_makes_side_products_unavailable(self):
        projection = full_projection()
        projection.update(
            {
                "home_win_probability": 0.0,
                "away_win_probability": 0.0,
                "tie_probability": 1.0,
            }
        )
        projection["first_five"].update(
            {
                "home_win_probability": 0.0,
                "away_win_probability": 0.0,
                "tie_probability": 1.0,
            }
        )

        compared = compare_v1_v2(None, projection)

        for name in ("full_game_side", "first_five_side"):
            product = compared["products"][name]
            self.assertFalse(product["available"])
            self.assertEqual(
                product["raw_probabilities"],
                {"home": 0.0, "away": 0.0, "tie": 1.0},
            )
            self.assertIn("no_decisive_probability", product["limitations"])
        self.assertTrue(compared["products"]["full_game_total"]["available"])
        self.assertIn(
            "full_game_total",
            [row["product"] for row in compared["v2_diagnostic_priority"]],
        )

    def test_handicap_flips_team_and_line_when_cover_is_below_half(self):
        projection = full_projection()
        projection["products"]["handicap"] = {
            "selection": "HOME",
            "line": -1.5,
            "probability": 0.43,
        }

        product = compare_v1_v2(None, projection)["products"]["full_game_handicap"]

        self.assertEqual(product["selection"], "AWAY +1.5")
        self.assertAlmostEqual(product["selection_probability"], 0.57)
        self.assertEqual(product["raw_cover_probability"], 0.43)

    def test_total_equality_is_deterministic_and_disclosed(self):
        projection = full_projection()
        projection["products"]["total"]["probabilities"] = {
            "over": 0.48,
            "push": 0.04,
            "under": 0.48,
        }

        product = compare_v1_v2(None, projection)["products"]["full_game_total"]

        self.assertEqual(product["selection"], "8.5 언더")
        self.assertIn("equal_under_over_probability", product["limitations"])
        self.assertIn(
            "full_game_total",
            [row["product"] for row in compare_v1_v2(None, projection)["v2_diagnostic_priority"]],
        )

    def test_product_eligible_requires_an_exact_boolean(self):
        for value in (0, "false", [], {}, None):
            with self.subTest(value=value):
                projection = full_projection()
                projection["products"]["total"]["eligible"] = value
                with self.assertRaisesRegex(
                    ComparisonError,
                    r"^v2\.products\.total\.eligible must be boolean$",
                ):
                    compare_v1_v2(None, projection)

    def test_ineligible_product_is_explicitly_unavailable_and_unranked(self):
        projection = full_projection()
        projection["products"]["total"]["eligible"] = False

        compared = compare_v1_v2(None, projection)

        total = compared["products"]["full_game_total"]
        self.assertFalse(total["available"])
        self.assertIn("product_ineligible", total["limitations"])
        self.assertNotIn(
            "full_game_total",
            [row["product"] for row in compared["v2_diagnostic_priority"]],
        )

    def test_unavailable_market_or_product_status_suppresses_contained_product(self):
        for level in ("market", "product"):
            with self.subTest(level=level):
                projection = full_projection()
                total = projection["products"].pop("total")
                if level == "market":
                    projection["market_evaluation"] = {
                        "status": "unavailable",
                        "products": {"full_game_total": total},
                    }
                else:
                    total["status"] = "unavailable"
                    projection["products"]["total"] = total

                compared = compare_v1_v2(None, projection)

                product = compared["products"]["full_game_total"]
                self.assertFalse(product["available"])
                self.assertNotIn(
                    "full_game_total",
                    [row["product"] for row in compared["v2_diagnostic_priority"]],
                )

    def test_unavailable_market_status_prevents_direct_product_resurrection(self):
        projection = full_projection()
        projection["market_evaluation"] = {
            "status": "unavailable",
            "products": {},
            "unavailable_products": {},
        }

        compared = compare_v1_v2(None, projection)

        for name in (
            "full_game_side",
            "full_game_total",
            "full_game_handicap",
            "first_five_side",
            "first_five_total",
        ):
            self.assertFalse(compared["products"][name]["available"])
            self.assertNotIn(
                name,
                [row["product"] for row in compared["v2_diagnostic_priority"]],
            )
        self.assertEqual(
            compared["products"]["full_game_side"]["raw_probabilities"],
            {"home": 0.60, "away": 0.30, "tie": 0.10},
        )

    def test_product_specific_market_unavailability_prevents_direct_fallback(self):
        projection = full_projection()
        projection["market_evaluation"] = {
            "status": "partial",
            "products": {},
            "unavailable_products": {
                "full_game_total": "full_game_total_threshold_missing"
            },
        }

        compared = compare_v1_v2(None, projection)

        total = compared["products"]["full_game_total"]
        self.assertFalse(total["available"])
        self.assertIn("market_product_unavailable", total["limitations"])
        self.assertIn("full_game_total_threshold_missing", total["limitations"])
        self.assertNotIn(
            "full_game_total",
            [row["product"] for row in compared["v2_diagnostic_priority"]],
        )
        self.assertTrue(compared["products"]["full_game_handicap"]["available"])

    def test_unavailable_product_reasons_require_nonempty_exact_strings(self):
        invalid_reasons = (None, True, 1, 1.5, [], {}, "", "   ")
        for product_name in (
            "full_game_total",
            "first_five_total",
            "first_five_handicap",
        ):
            for reason in invalid_reasons:
                with self.subTest(product=product_name, reason=reason):
                    projection = full_projection()
                    projection["market_evaluation"] = {
                        "status": "partial",
                        "products": {},
                        "unavailable_products": {product_name: reason},
                    }
                    with self.assertRaisesRegex(
                        ComparisonError,
                        rf"^market_evaluation\.unavailable_products\.{product_name} "
                        r"must be a non-empty string$",
                    ):
                        compare_v1_v2(None, projection)

    def test_unavailable_product_reasons_are_trimmed_and_preserved(self):
        projection = full_projection()
        projection["market_evaluation"] = {
            "status": "partial",
            "products": {},
            "unavailable_products": {
                "full_game_total": "  full_game_total_threshold_missing  ",
            },
        }

        compared = compare_v1_v2(None, projection)

        limitations = compared["products"]["full_game_total"]["limitations"]
        self.assertIn("full_game_total_threshold_missing", limitations)
        self.assertNotIn("  full_game_total_threshold_missing  ", limitations)

    def test_nonempty_unavailable_products_require_explicit_market_status(self):
        projection = full_projection()
        projection["market_evaluation"] = {
            "products": {},
            "unavailable_products": {
                "first_five_handicap": "first_five_handicap_threshold_missing"
            },
        }

        with self.assertRaisesRegex(
            ComparisonError,
            r"^v2\.market_evaluation\.status is required when "
            r"unavailable_products are present$",
        ):
            compare_v1_v2(None, projection)

    def test_unavailable_product_keys_are_exact_supported_product_ids(self):
        invalid_keys = (
            None,
            1,
            ("full_game_total",),
            "",
            "   ",
            "future_product",
            ProductKeySubclass("full_game_total"),
            HostileProductKey(),
        )
        for product_name in invalid_keys:
            with self.subTest(product=type(product_name).__name__):
                projection = full_projection()
                projection["market_evaluation"] = {
                    "status": "partial",
                    "products": {},
                    "unavailable_products": {product_name: "threshold_missing"},
                }
                with self.assertRaisesRegex(
                    ComparisonError,
                    r"^market_evaluation\.unavailable_products key must be an exact "
                    r"supported product ID$",
                ):
                    compare_v1_v2(None, projection)

    def test_known_undisplayed_market_product_is_validated_then_ignored(self):
        projection = full_projection()
        projection["market_evaluation"] = {
            "status": "partial",
            "products": {},
            "unavailable_products": {
                "first_five_handicap": "  first_five_handicap_threshold_missing  "
            },
        }

        compared = compare_v1_v2(None, projection)

        self.assertNotIn("first_five_handicap", compared["products"])
        self.assertNotIn(
            "first_five_handicap",
            [row["product"] for row in compared["v2_diagnostic_priority"]],
        )

    def test_real_no_threshold_projection_accepts_known_undisplayed_product(self):
        pregame = json.loads(SIMULATION_FIXTURE.read_text(encoding="utf-8"))
        fitted = json.loads(FITTED_FIXTURE.read_text(encoding="utf-8"))
        projection = run_projection(pregame, fitted).to_dict()
        self.assertEqual(projection["market_evaluation"]["status"], "unavailable")
        self.assertIn(
            "first_five_handicap",
            projection["market_evaluation"]["unavailable_products"],
        )

        compared = compare_v1_v2(None, projection)

        self.assertNotIn("first_five_handicap", compared["products"])
        self.assertTrue(
            all(not product["available"] for product in compared["products"].values())
        )
        self.assertEqual(compared["v2_diagnostic_priority"], [])

    def test_real_available_projections_rank_only_available_market_products(self):
        pregame = json.loads(SIMULATION_FIXTURE.read_text(encoding="utf-8"))
        fitted = json.loads(FITTED_FIXTURE.read_text(encoding="utf-8"))
        cases = (
            (
                {
                    "thresholds": {
                        "full_game_total": 8.5,
                        "first_five_total": 4.5,
                    }
                },
                {"full_game_total", "first_five_total"},
                {"full_game_side", "full_game_handicap"},
            ),
            (
                {
                    "thresholds": {
                        "full_game_total": 8.5,
                        "first_five_handicap": {
                            "team_id": "LG",
                            "line": -1.5,
                        },
                    }
                },
                {"full_game_total"},
                {"full_game_side", "full_game_handicap", "first_five_total"},
            ),
        )
        for thresholds, available, unavailable in cases:
            with self.subTest(products=sorted(available)):
                projection = run_projection(pregame, fitted, thresholds).to_dict()
                market = projection["market_evaluation"]
                self.assertEqual(market["status"], "available")
                self.assertTrue(market["unavailable_products"])

                compared = compare_v1_v2(None, projection)

                ranked = {
                    row["product"] for row in compared["v2_diagnostic_priority"]
                }
                for product_name in available:
                    self.assertTrue(compared["products"][product_name]["available"])
                    self.assertIn(product_name, ranked)
                for product_name in unavailable:
                    self.assertFalse(compared["products"][product_name]["available"])
                    self.assertNotIn(product_name, ranked)
                    self.assertIn(
                        market["unavailable_products"][product_name],
                        compared["products"][product_name]["limitations"],
                    )
                self.assertNotIn("first_five_handicap", compared["products"])

    def test_all_market_statuses_accept_supported_unavailability(self):
        for status in ("available", "partial", "unavailable"):
            with self.subTest(status=status):
                projection = full_projection()
                projection["market_evaluation"] = {
                    "status": status,
                    "products": {},
                    "unavailable_products": {
                        "first_five_total": "first_five_total_threshold_missing"
                    },
                }

                compared = compare_v1_v2(None, projection)

                first_total = compared["products"]["first_five_total"]
                self.assertFalse(first_total["available"])
                self.assertIn(
                    "first_five_total_threshold_missing",
                    first_total["limitations"],
                )
                if status == "unavailable":
                    self.assertTrue(
                        all(
                            not product["available"]
                            for product in compared["products"].values()
                        )
                    )
                else:
                    self.assertIn(
                        "full_game_total",
                        [
                            row["product"]
                            for row in compared["v2_diagnostic_priority"]
                        ],
                    )

    def test_market_products_require_upstream_market_status(self):
        projection = {
            "baseball_projection": v2_projection(),
            "market_evaluation": {
                "products": {
                    "full_game_total": {
                        "available": True,
                        "line": 8.5,
                        "probabilities": {
                            "under": 0.52,
                            "over": 0.48,
                            "push": 0.0,
                        },
                    }
                }
            },
        }

        with self.assertRaisesRegex(
            ComparisonError,
            r"^v2\.market_evaluation\.status is required when products are present$",
        ):
            compare_v1_v2(None, projection)

    def test_direct_side_must_match_computed_display_selection(self):
        projection = full_projection()
        projection["products"]["side"] = {
            "selection": "AWAY",
            "probability": 0.99,
        }

        with self.assertRaisesRegex(
            ComparisonError,
            r"^full_game_side direct selection contradicts computed selection$",
        ):
            compare_v1_v2(None, projection)

    def test_coherent_direct_side_matches_no_tie_probability(self):
        compared = compare_v1_v2(None, full_projection())

        side = compared["products"]["full_game_side"]
        self.assertEqual(side["selection"], "HOME 승")
        self.assertAlmostEqual(side["selection_probability"], 2.0 / 3.0)

    def test_direct_only_side_uses_declared_no_tie_display_probability(self):
        compared = compare_v1_v2(
            None,
            {
                "products": {
                    "side": {"selection": "AWAY", "probability": 0.70}
                }
            },
        )

        side = compared["products"]["full_game_side"]
        self.assertEqual(side["selection"], "AWAY 승")
        self.assertEqual(side["selection_probability"], 0.70)
        self.assertAlmostEqual(side["conditional_probabilities"]["home"], 0.30)
        self.assertAlmostEqual(side["conditional_probabilities"]["away"], 0.70)

    def test_v1_categorical_order_and_agreements_are_preserved(self):
        v1 = {
            "categorical": {
                "first_five": "HOME",
                "totals": {"first_five": "over", "full_game": "under"},
                "side": "AWAY",
                "run_line": {"team_id": "HOME", "line": -1.5},
            }
        }

        compared = compare_v1_v2(v1, full_projection())

        self.assertEqual(
            [row["product"] for row in compared["v1_final_priority"]],
            [
                "first_five_side",
                "first_five_total",
                "full_game_total",
                "full_game_side",
                "full_game_handicap",
            ],
        )
        self.assertEqual(compared["agreements"]["full_game_total"], "agree")
        self.assertEqual(compared["agreements"]["full_game_side"], "disagree")

    def test_integrated_side_family_is_blocked_when_moneyline_agrees_but_handicap_team_differs(self):
        v1 = {
            "categorical": {
                "side": "HOME",
                "run_line": {"team_id": "HOME", "line": -1.5},
            }
        }
        projection = full_projection()
        projection["products"]["handicap"] = {
            "selection": "AWAY",
            "line": 1.5,
            "probability": 0.64,
        }

        compared = compare_v1_v2(v1, projection)

        self.assertEqual(compared["agreements"]["full_game_side"], "agree")
        self.assertEqual(compared["agreements"]["full_game_handicap"], "disagree")
        self.assertEqual(
            compared["integrated_priority_blocks"],
            [
                {
                    "product": "full_game_side",
                    "reason": "side_handicap_family_conflict",
                },
                {
                    "product": "full_game_handicap",
                    "reason": "side_handicap_family_conflict",
                },
            ],
        )

    def test_same_handicap_team_with_different_line_does_not_create_family_conflict(self):
        v1 = {
            "categorical": {
                "side": "HOME",
                "run_line": {"team_id": "HOME", "line": 1.5},
            }
        }
        projection = full_projection()
        projection["products"]["handicap"] = {
            "selection": "HOME",
            "line": -1.5,
            "probability": 0.64,
        }

        compared = compare_v1_v2(v1, projection)

        self.assertEqual(compared["agreements"]["full_game_side"], "agree")
        self.assertEqual(compared["agreements"]["full_game_handicap"], "disagree")
        self.assertEqual(compared["integrated_priority_blocks"], [])

    def test_v1_first_five_under_is_recorded_for_shadow_monitoring_only(self):
        compared = compare_v1_v2(
            {"categorical": {"totals": {"first_five": "under"}}},
            full_projection(),
        )

        self.assertEqual(
            compared["monitoring"],
            [
                {
                    "model": "V1",
                    "product": "first_five_total",
                    "selection": "under",
                    "reason": "v1_first_five_under_bias_monitor",
                }
            ],
        )
        self.assertIn(
            "first_five_total",
            {row["product"] for row in compared["v1_final_priority"]},
        )

    def test_team_specific_market_block_does_not_hide_opposite_displayed_handicap(self):
        projection = full_projection()
        projection["market_evaluation"] = {
            "priority_blocks": [{
                "kind": "handicap",
                "segment": "full_game",
                "team_id": "AWAY",
                "line": 1.5,
                "reason": "newcomer_starter_sample_gate",
            }]
        }

        compared = compare_v1_v2(None, projection)

        handicap = compared["products"]["full_game_handicap"]
        self.assertEqual(handicap["team_id"], "HOME")
        self.assertTrue(handicap["available"])
        self.assertNotIn(
            "newcomer_starter_sample_gate",
            handicap["limitations"],
        )
        self.assertIn(
            "full_game_handicap",
            {row["product"] for row in compared["v2_diagnostic_priority"]},
        )

    def test_missing_products_are_explicitly_unavailable(self):
        compared = compare_v1_v2(None, v2_projection())

        for name in (
            "full_game_total",
            "full_game_handicap",
            "first_five_side",
            "first_five_total",
        ):
            self.assertFalse(compared["products"][name]["available"])
            self.assertEqual(compared["agreements"][name], "unavailable")

    def test_rejects_malformed_probabilities_and_unsupported_handicap(self):
        invalid_values = (float("nan"), float("inf"), -0.01, "0.6", True)
        for value in invalid_values:
            with self.subTest(value=value):
                projection = v2_projection()
                projection["home_win_probability"] = value
                with self.assertRaises(ComparisonError):
                    compare_v1_v2(None, projection)

        incoherent = v2_projection(home=0.8, away=0.4, tie=0.1)
        with self.assertRaises(ComparisonError):
            compare_v1_v2(None, incoherent)

        bad_handicap = full_projection()
        bad_handicap["products"]["handicap"]["line"] = -2.5
        with self.assertRaises(ComparisonError):
            compare_v1_v2(None, bad_handicap)

        with self.assertRaises(ComparisonError):
            compare_v1_v2([], v2_projection())
        with self.assertRaises(ComparisonError):
            compare_v1_v2(None, [])
        with self.assertRaises(ComparisonError):
            compare_v1_v2(None, HostileMapping())

        unknown_block = v2_projection()
        unknown_block["market_evaluation"] = {
            "priority_blocks": [{"kind": "mystery", "reason": "must_not_be_hidden"}]
        }
        with self.assertRaises(ComparisonError):
            compare_v1_v2(None, unknown_block)

    def test_oversized_probability_uses_field_specific_comparison_error(self):
        projection = v2_projection()
        projection["home_win_probability"] = 10**10000

        with self.assertRaisesRegex(
            ComparisonError,
            r"^v2\.home_win_probability must be finite$",
        ):
            compare_v1_v2(None, projection)

    def test_oversized_market_lines_use_field_specific_comparison_errors(self):
        cases = (
            ("total", "full_game_total.line"),
            ("handicap", "full_game_handicap.line"),
        )
        for product, field in cases:
            with self.subTest(product=product):
                projection = full_projection()
                projection["products"][product]["line"] = 10**10000
                with self.assertRaisesRegex(
                    ComparisonError,
                    rf"^{field} must be finite$",
                ):
                    compare_v1_v2(None, projection)

    def test_hostile_float_subclass_is_rejected_before_conversion(self):
        projection = v2_projection()
        projection["home_win_probability"] = HostileFloat(0.6)

        with self.assertRaisesRegex(
            ComparisonError,
            r"^v2\.home_win_probability must be numeric$",
        ):
            compare_v1_v2(None, projection)

    def test_inputs_cannot_mutate_output_and_output_is_json_serializable(self):
        v1 = v1_pick()
        v2 = full_projection()
        compared = compare_v1_v2(v1, v2)

        v1["side"] = "CHANGED"
        v2["products"]["total"]["line"] = 99.5

        self.assertEqual(compared["v1_final_priority"][0]["selection"], "HOME 승")
        self.assertEqual(compared["products"]["full_game_total"]["line"], 8.5)
        json.dumps(compared, ensure_ascii=False, allow_nan=False)

    def test_prices_do_not_change_probabilities_or_ranking(self):
        baseline = full_projection()
        priced = copy.deepcopy(baseline)
        priced["odds"] = {"home": 9.99, "away": 1.01}
        priced["market_evaluation"] = {"prices": {"under": 4.5, "over": 1.1}}

        first = compare_v1_v2(None, baseline)
        second = compare_v1_v2(None, priced)

        self.assertEqual(first["products"], second["products"])
        self.assertEqual(first["v2_diagnostic_priority"], second["v2_diagnostic_priority"])


if __name__ == "__main__":
    unittest.main()
