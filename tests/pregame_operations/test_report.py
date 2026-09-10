from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import unittest
from unittest.mock import patch

from analysis_tools.model_v2 import market as market_module
from analysis_tools.model_v2 import report as report_module
from analysis_tools.model_v2.comparison import compare_v1_v2
from analysis_tools.model_v2.run_conversion_support import (
    build_run_conversion_gate,
)
from analysis_tools.pregame_pipeline import orchestrator as orchestrator_module
from analysis_tools.pregame_operations.report import render_confirmed_report


def _canonical_draw_hash(rows):
    encoded = json.dumps(
        [list(row) for row in rows],
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _named_contracts(value, fragment, path="$"):
    found = {}
    if isinstance(value, dict):
        for key, item in value.items():
            child = f"{path}.{key}"
            if fragment in key:
                found[child] = deepcopy(item)
            found.update(_named_contracts(item, fragment, child))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            found.update(
                _named_contracts(item, fragment, f"{path}[{index}]")
            )
    return found


class ConfirmedReportTest(unittest.TestCase):
    def setUp(self):
        self.early_game = "20260724-NC-SSG"
        self.late_game = "20260724-KT-LG"
        self.packet = {
            "schema_version": "pregame-analysis-packet.v1",
            "game_date": "2026-07-24",
            "confirmed_lineups": {
                self.late_game: self._lineup(
                    self.late_game,
                    away="KT",
                    home="LG",
                    first_pitch="2026-07-24T18:31:00+09:00",
                ),
                self.early_game: self._lineup(
                    self.early_game,
                    away="NC",
                    home="SSG",
                    first_pitch="2026-07-24T18:30:00+09:00",
                ),
            },
            "response_aggregates": {
                self.early_game: {
                    "away": {
                        "all": {"pitch_avg": 0.2784, "velocity_avg": 0.2854},
                        "top_six": {
                            "pitch_avg": 0.3014,
                            "velocity_avg": 0.2994,
                        },
                    },
                    "home": {
                        "all": {"pitch_avg": 0.2494, "velocity_avg": 0.2514},
                        "top_six": {
                            "pitch_avg": 0.2604,
                            "velocity_avg": 0.2624,
                        },
                    },
                },
                self.late_game: {
                    "away": {
                        "all": {"pitch_avg": 0.271, "velocity_avg": 0.269},
                        "top_six": {"pitch_avg": 0.280, "velocity_avg": 0.281},
                    },
                    "home": {
                        "all": {"pitch_avg": 0.290, "velocity_avg": 0.292},
                        "top_six": {"pitch_avg": 0.300, "velocity_avg": 0.304},
                    },
                },
            },
            "hitter_responses": {
                f"{self.early_game}:away:NC-H1": {
                    "player_id": "NC-H1",
                    "pitch_avg": 0.3554,
                    "velocity_avg": 0.3444,
                    "pitch_opportunities": 80,
                    "velocity_opportunities": 70,
                },
                f"{self.early_game}:away:NC-H2": {
                    "player_id": "NC-H2",
                    "pitch_avg": 0.3204,
                    "velocity_avg": 0.3104,
                    "pitch_opportunities": 70,
                    "velocity_opportunities": 60,
                },
            },
            "starter_pitch_mixes": {
                "SSG-SP": {
                    "full_pitch_mix": [
                        {"pitch_type": "포심", "usage": 0.55},
                        {"pitch_type": "포크", "usage": 0.30},
                    ],
                    "top3_velocity_mix": [
                        {
                            "pitch_type": "포심",
                            "usage": 0.55,
                            "velocity_kph": 149.2,
                        },
                        {
                            "pitch_type": "포크",
                            "usage": 0.30,
                            "velocity_kph": 137.4,
                        },
                    ],
                },
                "NC-SP": {
                    "full_pitch_mix": [
                        {"pitch_type": "슬라이더", "usage": 0.47}
                    ],
                    "top3_velocity_mix": [
                        {
                            "pitch_type": "슬라이더",
                            "usage": 0.47,
                            "velocity_kph": 139.1,
                        }
                    ],
                },
            },
            "batting_cycles": {
                team: self._operational_cycle(team)
                for team in ("NC", "SSG", "KT", "LG")
            },
            "bullpen": {
                "NC": {
                    "team_id": "NC",
                    "effective_date": "2026-07-24T00:00:00+09:00",
                    "relievers": [
                        {
                            "name": "NC Core",
                            "player_id": "NC-RP1",
                            "role_tier": "core",
                            "availability": 0.72,
                            "recent_appearances": [
                                {"game_date": "2026-07-23", "pitches": 18, "runs": 0},
                                {"game_date": "2026-07-22", "pitches": 16, "runs": 0},
                            ],
                        },
                        {
                            "name": "NC Low",
                            "player_id": "NC-RP2",
                            "role_tier": "low",
                            "availability": 1.0,
                            "recent_appearances": [],
                        },
                    ],
                }
            },
            "data_limitations": ["포수 프레이밍 자료 일부 미확보"],
        }
        self.v1 = {
            self.early_game: self._v1(
                self.early_game,
                "NC",
                "SSG",
                priorities=[
                    {
                        "product": "full_game_total",
                        "selection": "8.5 언더",
                        "score": 88,
                    },
                    {
                        "product": "full_game_side",
                        "selection": "NC 승",
                        "score": 88,
                    },
                    {
                        "product": "full_game_handicap",
                        "selection": "NC -1.5",
                        "score": 86,
                    },
                    {
                        "product": "first_five_side",
                        "selection": "SSG 5이닝 승",
                        "score": 99,
                    },
                ],
            ),
            self.late_game: self._v1(
                self.late_game,
                "KT",
                "LG",
                priorities=[
                    {
                        "product": "first_five_total",
                        "selection": "4.5 오버",
                        "score": 81,
                    }
                ],
            ),
        }
        self.v2 = {
            "schema_version": "v2-live-slate.v1",
            "game_date": "2026-07-24",
            "games": {
                self.early_game: self._v2_game(
                    self.early_game, "NC", "SSG", 0.61234
                ),
                self.late_game: self._v2_game(
                    self.late_game, "KT", "LG", 0.53456
                ),
            },
        }

    def test_report_contains_required_sections_and_filters_opposite_priority(self):
        text = render_confirmed_report(self.packet, self.v1, self.v2)

        for heading in (
            "상품별 통합표",
            "구종·구속 대응",
            "타격 사이클",
            "불펜",
            "경기 리뷰",
            "통합 우선순위",
            "제한 사항",
        ):
            self.assertIn(f"## {heading}", text)
        priority = text.split("## 통합 우선순위", 1)[1].split(
            "## 제한 사항", 1
        )[0]
        self.assertIn("NC 승", priority)
        self.assertIn("NC -1.5", priority)
        self.assertNotIn("SSG 5이닝 승", priority)
        self.assertLess(priority.index("NC 승"), priority.index("8.5 언더"))
        self.assertLess(priority.index("8.5 언더"), priority.index("NC -1.5"))

    def test_report_sorts_games_and_formats_avg_and_v2_probabilities(self):
        text = render_confirmed_report(self.packet, self.v1, self.v2)

        product_table = text.split("## 상품별 통합표", 1)[1].split(
            "## 구종·구속 대응", 1
        )[0]
        self.assertLess(
            product_table.index(self.early_game),
            product_table.index(self.late_game),
        )
        self.assertIn("0.278/0.285", text)
        self.assertIn("0.301/0.299", text)
        self.assertIn("61.2% (무승부 제외)", product_table)
        self.assertIn("NC Hitter 1 0.355/0.344", text)
        self.assertIn(
            "SSG Starter(좌) · 포심 55.0%, 포크 30.0% · "
            "구속 포심 149.2km/h, 포크 137.4km/h",
            text,
        )

    def test_first_five_total_stays_visible_but_is_filtered_from_priority(self):
        v2 = deepcopy(self.v2)
        game = v2["games"][self.late_game]
        game["baseball_projection"]["score_summary"]["first_five_total"] = {
            "mean": 5.1,
            "stddev": 1.0,
        }
        thresholds = deepcopy(game["market_evaluation"]["threshold_snapshot"])
        thresholds["first_five_total"] = 4.5
        market = market_module.translate_thresholds(
            game["baseball_projection"],
            thresholds,
            priority_context=game["priority_context"],
        )
        snapshot = market_module.normalize_thresholds(thresholds)
        market["threshold_snapshot"] = thresholds
        market["provenance"] = dict(snapshot.provenance)
        game["market_evaluation"] = market
        game["comparison"] = compare_v1_v2(self.v1[self.late_game], game)

        rendered = render_confirmed_report(self.packet, self.v1, v2)
        product_table = rendered.split("## 상품별 통합표", 1)[1].split(
            "## 구종·구속 대응", 1
        )[0]
        priority = rendered.split("## 통합 우선순위", 1)[1].split(
            "## 제한 사항", 1
        )[0]

        self.assertIn("4.5 오버", product_table)
        self.assertRegex(product_table, r"\d{2}\.\d%")
        self.assertNotIn("4.5 오버", priority)
        self.assertIn(
            "5이닝 득점 교정 검증 중이라 통합 우선순위 제외", rendered
        )

    def test_partial_first_five_only_market_keeps_mandatory_quarantine(self):
        v1 = deepcopy(self.v1)
        v1[self.late_game]["categorical"]["priority_scores"].append(
            {
                "product": "full_game_total",
                "selection": "9.5 언더",
                "score": 80,
            }
        )
        v2 = deepcopy(self.v2)
        game = v2["games"][self.late_game]
        game["baseball_projection"]["score_summary"]["first_five_total"] = {
            "mean": 5.1,
            "stddev": 1.0,
        }
        policy = game["priority_context"]["priority_guardrails"]
        game["priority_context"] = {
            "priority_guardrails": {
                key: policy[key]
                for key in (
                    "minimum_bullpen_confidence",
                    "weak_under_edge_ceiling",
                    "newcomer_max_outs",
                    "newcomer_max_pitch_mix_opportunities",
                )
            }
        }
        thresholds = {"first_five_total": 4.5}
        market = market_module.translate_thresholds(
            game["baseball_projection"],
            thresholds,
            priority_context=game["priority_context"],
        )
        self.assertEqual(market["status"], "partial")
        snapshot = market_module.normalize_thresholds(thresholds)
        market["threshold_snapshot"] = thresholds
        market["provenance"] = dict(snapshot.provenance)
        game["market_evaluation"] = market
        game["comparison"] = compare_v1_v2(v1[self.late_game], game)

        rendered = render_confirmed_report(self.packet, v1, v2)
        product_table = rendered.split("## 상품별 통합표", 1)[1].split(
            "## 구종·구속 대응", 1
        )[0]
        priority = rendered.split("## 통합 우선순위", 1)[1].split(
            "## 제한 사항", 1
        )[0]

        self.assertIn("4.5 오버", product_table)
        self.assertNotIn("4.5 오버", priority)
        self.assertIn("9.5 언더", priority)
        self.assertIn(
            "5이닝 득점 교정 검증 중이라 통합 우선순위 제외", rendered
        )

    def test_partial_full_game_total_cannot_authorize_legacy_filtering(self):
        baseline = self._priority_bytes(
            render_confirmed_report(self.packet, self.v1, self.v2)
        )
        v2 = deepcopy(self.v2)
        game = v2["games"][self.early_game]
        self._use_legacy_guardrail_context(game)
        game["priority_context"]["bullpen_confidence"]["away"] = 0.19
        thresholds = {"full_game_total": 8.5}
        market = market_module.translate_thresholds(
            game["baseball_projection"],
            thresholds,
            priority_context=game["priority_context"],
        )
        self.assertEqual(market["status"], "partial")
        self.assertEqual(set(market["products"]), {"full_game_total"})
        self.assertEqual(market["priority_blocks"], [self._weak_under_block()])
        snapshot = market_module.normalize_thresholds(thresholds)
        market["threshold_snapshot"] = thresholds
        market["provenance"] = dict(snapshot.provenance)
        game["market_evaluation"] = market
        game["comparison"] = compare_v1_v2(self.v1[self.early_game], game)

        rendered = render_confirmed_report(self.packet, self.v1, v2)
        product_table = rendered.split("## 상품별 통합표", 1)[1].split(
            "## 구종·구속 대응", 1
        )[0]

        self.assertIn("8.5 언더", product_table)
        self.assertEqual(self._priority_bytes(rendered), baseline)

    def test_unavailable_run_conversion_support_renders_korean_reason(self):
        v2 = deepcopy(self.v2)
        game = v2["games"][self.early_game]
        active = self._run_conversion_evidence(traffic_lift=0.08)
        game["priority_context"]["run_conversion_gate"] = (
            build_run_conversion_gate(active, active, None)
        )
        self.assertIsNone(
            game["priority_context"]["run_conversion_gate"]["home"][
                "minimum_confidence"
            ]
        )
        market = self._install_producer_market(game)
        game["comparison"] = compare_v1_v2(
            self.v1[self.early_game], game
        )

        self.assertIn(
            "run_conversion_support_artifact_unavailable",
            {row["reason"] for row in market["priority_blocks"]},
        )
        rendered = render_confirmed_report(self.packet, self.v1, v2)
        priority = self._priority_bytes(rendered).decode("utf-8")

        self.assertNotIn("NC 승", priority)
        self.assertIn(
            "득점 전환 교정 근거가 없어 우선순위 제외", rendered
        )
        self.assertNotIn(
            "run_conversion_support_artifact_unavailable", rendered
        )

    def test_partial_first_five_grants_only_mandatory_coexisting_block(self):
        v1 = deepcopy(self.v1)
        priorities = v1[self.late_game]["categorical"]["priority_scores"]
        priorities.extend(
            (
                {
                    "product": "first_five_side",
                    "selection": "KT 5이닝 승",
                    "score": 80,
                },
                {
                    "product": "full_game_total",
                    "selection": "9.5 언더",
                    "score": 79,
                },
            )
        )
        v2 = deepcopy(self.v2)
        game = v2["games"][self.late_game]
        game["baseball_projection"]["score_summary"]["first_five_total"] = {
            "mean": 5.1,
            "stddev": 1.0,
        }
        self._use_legacy_guardrail_context(game)
        game["priority_context"]["run_conversion_gate"] = {
            "home": {"supported": False},
            "away": {"supported": False},
        }
        thresholds = {"first_five_total": 4.5}
        market = market_module.translate_thresholds(
            game["baseball_projection"],
            thresholds,
            priority_context=game["priority_context"],
        )
        reasons = [row["reason"] for row in market["priority_blocks"]]
        self.assertIn("first_five_total_calibration_pending", reasons)
        self.assertIn("run_conversion_gate_failed", reasons)
        snapshot = market_module.normalize_thresholds(thresholds)
        market["threshold_snapshot"] = thresholds
        market["provenance"] = dict(snapshot.provenance)
        game["market_evaluation"] = market
        game["comparison"] = compare_v1_v2(v1[self.late_game], game)

        rendered = render_confirmed_report(self.packet, v1, v2)
        priority = self._priority_bytes(rendered).decode("utf-8")

        self.assertNotIn("4.5 오버", priority)
        self.assertIn("KT 5이닝 승", priority)
        self.assertIn("9.5 언더", priority)

    def test_first_five_quarantine_coexists_with_side_family_conflict(self):
        v1 = deepcopy(self.v1)
        v1[self.early_game]["categorical"]["priority_scores"].append(
            {
                "product": "first_five_total",
                "selection": "5.5 오버",
                "score": 85,
            }
        )
        v2 = deepcopy(self.v2)
        self._set_market_bound_comparison_conflict(v1, v2)
        game = v2["games"][self.early_game]
        game["baseball_projection"]["score_summary"]["first_five_total"] = {
            "mean": 5.1,
            "stddev": 1.0,
        }
        thresholds = deepcopy(game["market_evaluation"]["threshold_snapshot"])
        thresholds["first_five_total"] = 4.5
        market = market_module.translate_thresholds(
            game["baseball_projection"],
            thresholds,
            priority_context=game["priority_context"],
        )
        snapshot = market_module.normalize_thresholds(thresholds)
        market["threshold_snapshot"] = thresholds
        market["provenance"] = dict(snapshot.provenance)
        game["market_evaluation"] = market
        game["comparison"] = compare_v1_v2(v1[self.early_game], game)
        self.assertEqual(len(game["comparison"]["integrated_priority_blocks"]), 3)

        rendered = render_confirmed_report(self.packet, v1, v2)
        priority = rendered.split("## 통합 우선순위", 1)[1].split(
            "## 제한 사항", 1
        )[0]

        self.assertNotIn("NC 승", priority)
        self.assertNotIn("NC -1.5", priority)
        self.assertNotIn("5.5 오버", priority)
        self.assertIn("8.5 언더", priority)
        self.assertIn("승패와 1.5 핸디캡 방향 충돌", rendered)
        self.assertIn(
            "5이닝 득점 교정 검증 중이라 통합 우선순위 제외", rendered
        )

    def test_v2_empty_selection_renders_unavailable_with_probability(self):
        v2 = deepcopy(self.v2)
        products = v2["games"][self.early_game]["comparison"]["products"]
        products["full_game_side"]["selection"] = None
        products["full_game_total"]["selection"] = ""

        text = render_confirmed_report(self.packet, self.v1, v2)
        product_table = text.split("## 상품별 통합표", 1)[1].split(
            "## 구종·구속 대응", 1
        )[0]

        self.assertNotIn("| None |", product_table)
        self.assertNotIn("|  | 57.9%", product_table)
        self.assertIn("| 이용 불가 | 61.2% (무승부 제외) |", product_table)
        self.assertIn("| 이용 불가 | 57.9% |", product_table)

    def test_report_rejects_directional_only_v2_game(self):
        v2 = deepcopy(self.v2)
        v2["games"][self.early_game]["status"] = "directional_only"

        with self.assertRaisesRegex(
            ValueError,
            "source-backed projected V2 game",
        ):
            render_confirmed_report(self.packet, self.v1, v2)

    def test_report_requires_executed_priority_guardrail_contract(self):
        v2 = deepcopy(self.v2)
        del v2["games"][self.early_game]["priority_context"]

        with self.assertRaisesRegex(
            ValueError,
            "priority guardrail contract",
        ):
            render_confirmed_report(self.packet, self.v1, v2)

    def test_report_never_infers_priority_from_narrative(self):
        v1 = deepcopy(self.v1)
        v1[self.late_game]["categorical"]["priority_scores"] = []
        v1[self.late_game]["narrative"]["text"] = "LG 승을 최우선으로 추천"

        text = render_confirmed_report(self.packet, v1, self.v2)
        priority = text.split("## 통합 우선순위", 1)[1].split(
            "## 제한 사항", 1
        )[0]

        self.assertNotIn("LG 승", priority)

    def test_report_preserves_overall_and_opposing_hand_cycle_windows(self):
        packet = deepcopy(self.packet)
        packet["batting_cycles"]["NC"] = {
            "team_id": "NC",
            "overall": {
                "season": self._cycle_window(0.330, 0.390, 320),
                "windows": {
                    "30day": self._cycle_window(0.390, 0.470, 120),
                    "7day": self._cycle_window(0.420, 0.520, 45),
                    "3day": self._cycle_window(0.460, 0.580, 12),
                },
            },
            "opposing_hand": {
                "season": self._cycle_window(0.350, 0.410, 90),
                "windows": {
                    "30day": self._cycle_window(0.430, 0.540, 38),
                    "7day": self._cycle_window(0.470, 0.610, 22),
                },
            },
            "source_as_of": "2026-07-22 final",
        }

        text = render_confirmed_report(packet, self.v1, self.v2)
        cycle = text.split("## 타격 사이클", 1)[1].split("## 불펜", 1)[0]

        self.assertIn(
            "| NC · 통합 | 0.330/0.390 | 0.390/0.470 | "
            "0.420/0.520 | 0.460/0.580 |",
            cycle,
        )
        self.assertIn(
            "| NC · 상대손 | 0.350/0.410 | 0.430/0.540 | "
            "0.470/0.610 | 미확보 |",
            cycle,
        )
        self.assertIn(
            "| SSG · 통합 | 0.358/0.411 | 0.346/0.421 | "
            "0.317/0.402 | 0.395/0.450 | 0.395/0.450 |",
            cycle,
        )
        self.assertIn("2026-07-22 final", cycle)

    def test_report_preserves_legacy_cycle_windows_with_season(self):
        packet = deepcopy(self.packet)
        packet["batting_cycles"]["NC"] = {
            "team_id": "NC",
            "season": self._cycle_window(0.310, 0.370, 300),
            "month": self._cycle_window(0.330, 0.400, 100),
            "week": self._cycle_window(0.350, 0.430, 40),
            "3_day": self._cycle_window(0.390, 0.480, 15),
            "source_as_of": "legacy fixture",
        }

        text = render_confirmed_report(packet, self.v1, self.v2)
        cycle = text.split("## 타격 사이클", 1)[1].split("## 불펜", 1)[0]

        self.assertIn(
            "| NC · 통합 | 0.310/0.370 | 0.330/0.400 | "
            "0.350/0.430 | 0.390/0.480 |",
            cycle,
        )

    def test_direct_report_preserves_pre_task9_packet_behavior_and_bytes(self):
        packet = deepcopy(self.packet)
        packet_bytes = json.dumps(
            packet, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")

        rendered = render_confirmed_report(packet, self.v1, self.v2)

        self.assertIn("## 타격 사이클", rendered)
        self.assertNotIn("short_window_signal", rendered)
        self.assertEqual(
            json.dumps(
                packet, sort_keys=True, separators=(",", ":")
            ).encode("utf-8"),
            packet_bytes,
        )

    def test_unconfirmed_short_window_cold_is_suppressed_without_reversal(self):
        packet = deepcopy(self.packet)
        packet["batting_cycles"]["NC"] = self._short_window_cycle(
            "NC", confirm_30day=False
        )
        v1_before = deepcopy(self.v1)
        v2_before = deepcopy(self.v2)
        v2_probabilities = _named_contracts(self.v2, "probab")
        v2_confidence = _named_contracts(self.v2, "confidence")
        baseline_rendered = render_confirmed_report(
            self.packet, self.v1, self.v2
        )
        baseline = self._priority_bytes(baseline_rendered)
        baseline_selections = self._selection_bytes(baseline_rendered)

        rendered = render_confirmed_report(
            packet,
            self.v1,
            self.v2,
            short_window_signals=self._short_window_routes(packet),
        )

        self.assertEqual(self._priority_bytes(rendered), baseline)
        self.assertEqual(
            self._selection_bytes(rendered), baseline_selections
        )
        self.assertEqual(self.v1, v1_before)
        self.assertEqual(self.v2, v2_before)
        self.assertEqual(
            self._v1_side_total_selections(self.v1),
            self._v1_side_total_selections(v1_before),
        )
        self.assertEqual(_named_contracts(self.v2, "probab"), v2_probabilities)
        self.assertEqual(_named_contracts(self.v2, "confidence"), v2_confidence)
        priority = self._priority_bytes(rendered).decode("utf-8")
        self.assertIn("NC 승", priority)
        self.assertIn("8.5 언더", priority)
        self.assertIn("short_window_signal", rendered)
        self.assertIn("3day=24 PA", rendered)
        self.assertIn("7day=48 PA", rendered)
        self.assertIn("30day=120 PA", rendered)
        self.assertIn("opponent_hand=38 PA (confirmed=true)", rendered)
        self.assertIn("suppressed=true", rendered)
        signal_line = next(
            line
            for line in rendered.splitlines()
            if "NC: short_window_signal" in line
        )
        self.assertIn(self.early_game, signal_line)

    def test_opponent_hand_disagreement_cannot_reverse_side_or_total(self):
        packet = deepcopy(self.packet)
        packet["batting_cycles"]["NC"] = self._short_window_cycle(
            "NC", confirm_opponent=False
        )
        v1_before = deepcopy(self.v1)
        v2_before = deepcopy(self.v2)
        v2_probabilities = _named_contracts(self.v2, "probab")
        v2_confidence = _named_contracts(self.v2, "confidence")
        baseline_rendered = render_confirmed_report(
            self.packet, self.v1, self.v2
        )
        baseline = self._priority_bytes(baseline_rendered)
        baseline_selections = self._selection_bytes(baseline_rendered)

        rendered = render_confirmed_report(
            packet,
            self.v1,
            self.v2,
            short_window_signals=self._short_window_routes(packet),
        )

        self.assertEqual(self._priority_bytes(rendered), baseline)
        self.assertEqual(
            self._selection_bytes(rendered), baseline_selections
        )
        self.assertEqual(self.v1, v1_before)
        self.assertEqual(self.v2, v2_before)
        self.assertEqual(_named_contracts(self.v2, "probab"), v2_probabilities)
        self.assertEqual(_named_contracts(self.v2, "confidence"), v2_confidence)
        self.assertEqual(
            self._v1_side_total_selections(self.v1),
            self._v1_side_total_selections(v1_before),
        )
        priority = self._priority_bytes(rendered).decode("utf-8")
        self.assertIn("NC 승", priority)
        self.assertIn("8.5 언더", priority)
        self.assertIn("opponent_hand=38 PA (confirmed=false)", rendered)
        self.assertIn("suppressed=true", rendered)

    def test_confirmed_short_window_cold_records_lower_only_confidence(self):
        packet = deepcopy(self.packet)
        packet["batting_cycles"]["NC"] = self._short_window_cycle(
            "NC"
        )
        baseline_v2 = deepcopy(self.v2)

        rendered = render_confirmed_report(
            packet,
            self.v1,
            self.v2,
            short_window_signals=self._short_window_routes(packet),
        )

        self.assertIn("suppressed=false", rendered)
        self.assertIn("narrative_confidence=lower_only", rendered)
        self.assertEqual(self.v2, baseline_v2)
        signal = report_module.short_window_signal(
            packet["batting_cycles"]["NC"],
            minimum_plate_appearances=20,
        )
        floor = signal["samples"]["minimum_plate_appearances"]
        self.assertTrue(
            all(
                signal["windows"][name]["confirmation_passed"]
                for name in ("3day", "7day", "30day")
            )
        )
        for name, window in signal["windows"].items():
            if window["confirmation_passed"]:
                self.assertGreaterEqual(signal["samples"][name], floor)
        if signal["opponent_hand_confirmation"]["confirmation_passed"]:
            self.assertGreaterEqual(
                signal["samples"]["opponent_hand_30day"], floor
            )
        else:
            self.fail("opponent-hand confirmation should pass")

    def test_confirmed_report_uses_non_default_authoritative_pa_floor(self):
        packet = deepcopy(self.packet)
        packet["batting_cycles"]["NC"] = self._short_window_cycle("NC")

        rendered = render_confirmed_report(
            packet,
            self.v1,
            self.v2,
            short_window_signals=self._short_window_routes(packet, floor=40),
        )

        self.assertIn("floor=40 PA", rendered)
        self.assertIn("opponent_hand=38 PA (confirmed=false)", rendered)
        self.assertIn("suppressed=true", rendered)

    def test_legacy_v1_opposite_winning_directions_are_filtered(self):
        v1 = deepcopy(self.v1)
        categorical = v1[self.early_game]["categorical"]
        categorical["first_five"] = "SSG"

        text = render_confirmed_report(self.packet, v1, self.v2)
        priority = text.split("## 통합 우선순위", 1)[1].split(
            "## 제한 사항", 1
        )[0]
        limitations = text.split("## 제한 사항", 1)[1]

        self.assertIn("NC 승", priority)
        self.assertIn("NC -1.5", priority)
        self.assertNotIn("SSG 5이닝 승", priority)
        self.assertIn(
            "경기 단일 승리 방향과 충돌한 우선순위 제외",
            limitations,
        )

    def test_complete_integrated_side_family_pair_removes_both_in_any_order(self):
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                v2 = deepcopy(self.v2)
                self._set_market_bound_comparison_conflict(self.v1, v2)
                rows = v2["games"][self.early_game]["comparison"][
                    "integrated_priority_blocks"
                ]
                if reverse:
                    rows.reverse()

                text = render_confirmed_report(self.packet, self.v1, v2)
                priority = text.split("## 통합 우선순위", 1)[1].split(
                    "## 제한 사항", 1
                )[0]
                limitations = text.split("## 제한 사항", 1)[1]

                self.assertNotIn("NC 승", priority)
                self.assertNotIn("NC -1.5", priority)
                self.assertIn("8.5 언더", priority)
                self.assertIn(
                    "승패와 1.5 핸디캡 방향 충돌", limitations
                )

    def test_public_side_selection_roundtrips_from_producer_to_report(self):
        cases = (
            (
                "adjacent home",
                {"home": 0.450001, "away": 0.450000, "tie": 0.099999},
                "SSG",
            ),
            (
                "adjacent away",
                {"home": 0.450000, "away": 0.450001, "tie": 0.099999},
                "NC",
            ),
            (
                "exact tie",
                {"home": 0.45, "away": 0.45, "tie": 0.10},
                "SSG",
            ),
        )
        for label, probabilities, selected_team in cases:
            with self.subTest(label=label):
                v2 = deepcopy(self.v2)
                game = v2["games"][self.early_game]
                self._use_legacy_guardrail_context(game)
                game["priority_context"]["bullpen_confidence"][
                    "away"
                ] = 0.19
                projection = deepcopy(game["baseball_projection"])
                projection["winner_summary"] = {
                    "home_win_probability": probabilities["home"],
                    "away_win_probability": probabilities["away"],
                    "tie_probability": probabilities["tie"],
                }
                projection["score_summary"] = {
                    "full_game_total": {"mean": 8.42, "stddev": 1.0}
                }
                projection.pop("draws", None)
                thresholds = deepcopy(
                    game["market_evaluation"]["threshold_snapshot"]
                )
                market = market_module.translate_thresholds(
                    projection,
                    thresholds,
                    priority_context=game["priority_context"],
                )
                snapshot = market_module.normalize_thresholds(thresholds)
                market["threshold_snapshot"] = thresholds
                market["provenance"] = dict(snapshot.provenance)
                game["baseball_projection"] = projection
                game["market_evaluation"] = market
                game["comparison"] = compare_v1_v2(
                    self.v1[self.early_game], game
                )

                try:
                    validated = (
                        market_module.validated_integrated_market_evaluation(
                            market,
                            projection,
                            game["priority_context"],
                        )
                    )
                except market_module.MarketThresholdError as error:
                    self.fail(
                        f"producer side selection was rejected: {error}"
                    )
                rendered = render_confirmed_report(
                    self.packet, self.v1, v2
                )
                priority = self._priority_bytes(rendered).decode("utf-8")

                self.assertEqual(
                    market["products"]["full_game_side"][
                        "probabilities"
                    ],
                    probabilities,
                )
                self.assertIn(
                    {
                        "kind": "side",
                        "team_id": selected_team,
                        "reason": "side_priority_policy_missing",
                    },
                    market["priority_blocks"],
                )
                self.assertEqual(validated, (self._weak_under_block(),))
                self.assertNotIn("8.5 언더", priority)
                self.assertIn("NC 승", priority)

    def test_comparison_conflict_requires_complete_valid_market_collection(self):
        baseline = self._priority_bytes(
            render_confirmed_report(self.packet, self.v1, self.v2)
        )

        def missing_total(market):
            market["products"].pop("full_game_total")

        def malformed_priority_block(market):
            market["priority_blocks"].append(
                {"reason": "run_conversion_gate_failed"}
            )

        corruptions = (
            ("partial status", lambda market: market.update(status="partial")),
            (
                "unavailable status",
                lambda market: market.update(status="unavailable"),
            ),
            ("missing advertised total", missing_total),
            ("malformed untouched priority block", malformed_priority_block),
        )
        for label, corrupt in corruptions:
            with self.subTest(label=label):
                v2 = deepcopy(self.v2)
                self._set_market_bound_comparison_conflict(self.v1, v2)
                corrupt(
                    v2["games"][self.early_game]["market_evaluation"]
                )

                rendered = render_confirmed_report(self.packet, self.v1, v2)

                self.assertEqual(self._priority_bytes(rendered), baseline)

    def test_forged_comparison_handicap_without_market_product_preserves_v1(self):
        baseline = self._priority_bytes(
            render_confirmed_report(self.packet, self.v1, self.v2)
        )
        v2 = deepcopy(self.v2)
        game = v2["games"][self.early_game]
        self._bind_comparison_side_to_market(self.v1, game)
        game["comparison"]["products"]["full_game_handicap"] = (
            self._forged_comparison_handicap()
        )
        game["comparison"]["integrated_priority_blocks"] = (
            self._comparison_conflict_pair()
        )

        rendered = render_confirmed_report(self.packet, self.v1, v2)

        self.assertEqual(self._priority_bytes(rendered), baseline)

    def test_forged_comparison_handicap_different_from_market_preserves_v1(self):
        baseline = self._priority_bytes(
            render_confirmed_report(self.packet, self.v1, self.v2)
        )
        v2 = deepcopy(self.v2)
        game = v2["games"][self.early_game]
        self._set_market_handicap(game, selected_team="NC")
        self._bind_comparison_side_to_market(self.v1, game)
        game["comparison"]["products"]["full_game_handicap"] = (
            self._forged_comparison_handicap()
        )
        game["comparison"]["integrated_priority_blocks"] = (
            self._comparison_conflict_pair()
        )

        rendered = render_confirmed_report(self.packet, self.v1, v2)

        self.assertEqual(self._priority_bytes(rendered), baseline)

    def test_altered_comparison_agreements_do_not_override_causal_conflict(self):
        v2 = deepcopy(self.v2)
        self._set_market_bound_comparison_conflict(self.v1, v2)
        v2["games"][self.early_game]["comparison"]["agreements"] = {
            "full_game_side": "disagree",
            "full_game_handicap": "agree",
        }

        rendered = render_confirmed_report(self.packet, self.v1, v2)
        priority = self._priority_bytes(rendered).decode("utf-8")

        self.assertNotIn("NC 승", priority)
        self.assertNotIn("NC -1.5", priority)

    def test_categorical_conflict_filters_ranked_side_family_member(self):
        cases = (
            ("full_game_handicap", "NC 승"),
            ("full_game_side", "NC -1.5"),
        )
        for omitted_product, expected_filtered_selection in cases:
            with self.subTest(omitted_product=omitted_product):
                v1 = deepcopy(self.v1)
                priorities = v1[self.early_game]["categorical"][
                    "priority_scores"
                ]
                priorities[:] = [
                    row for row in priorities
                    if row["product"] != omitted_product
                ]
                v2 = deepcopy(self.v2)
                self._set_market_bound_comparison_conflict(v1, v2)

                rendered = render_confirmed_report(self.packet, v1, v2)
                priority = self._priority_bytes(rendered).decode("utf-8")

                self.assertNotIn(expected_filtered_selection, priority)

    def test_comparison_conflict_requires_projection_participant_identity(self):
        baseline = self._priority_bytes(
            render_confirmed_report(self.packet, self.v1, self.v2)
        )
        cases = ("third participant", "swapped participants")
        for label in cases:
            with self.subTest(label=label):
                v2 = deepcopy(self.v2)
                self._set_market_bound_comparison_conflict(self.v1, v2)
                game = v2["games"][self.early_game]
                side = game["market_evaluation"]["products"][
                    "full_game_side"
                ]
                handicap = game["market_evaluation"]["products"][
                    "full_game_handicap"
                ]
                if label == "third participant":
                    side["home_team"] = "THIRD"
                    handicap["displayed_selection"].update(
                        team_id="THIRD",
                        line=1.5,
                    )
                else:
                    side.update(
                        home_team="NC",
                        away_team="SSG",
                        probabilities={
                            "home": 0.60,
                            "away": 0.30,
                            "tie": 0.10,
                        },
                        conditional_probabilities={
                            "home": 2.0 / 3.0,
                            "away": 1.0 / 3.0,
                        },
                    )
                self._bind_comparison_conflict_from_producer(self.v1, game)

                rendered = render_confirmed_report(self.packet, self.v1, v2)

                self.assertEqual(self._priority_bytes(rendered), baseline)

    def test_injected_comparison_pair_without_handicap_product_preserves_v1_bytes(self):
        baseline = self._priority_bytes(
            render_confirmed_report(self.packet, self.v1, self.v2)
        )
        v2 = deepcopy(self.v2)
        v2["games"][self.early_game]["comparison"][
            "integrated_priority_blocks"
        ] = self._comparison_conflict_pair()

        rendered = render_confirmed_report(self.packet, self.v1, v2)

        self.assertEqual(self._priority_bytes(rendered), baseline)

    def test_forged_comparison_agreements_cannot_authorize_pair(self):
        baseline = self._priority_bytes(
            render_confirmed_report(self.packet, self.v1, self.v2)
        )
        v2 = deepcopy(self.v2)
        comparison = v2["games"][self.early_game]["comparison"]
        comparison["integrated_priority_blocks"] = (
            self._comparison_conflict_pair()
        )
        comparison["agreements"].update(
            full_game_side="agree",
            full_game_handicap="disagree",
        )
        comparison["products"]["full_game_handicap"] = {
            "available": True,
            "selection": "NC -1.5",
            "team_id": "NC",
            "line": -1.5,
            "selection_probability": 0.56,
            "probability_basis": "표시 핸디캡 적중확률",
            "limitations": [],
        }

        rendered = render_confirmed_report(self.packet, self.v1, v2)

        self.assertEqual(self._priority_bytes(rendered), baseline)

    def test_impossible_approved_comparison_collections_preserve_v1_bytes(self):
        baseline = render_confirmed_report(self.packet, self.v1, self.v2)
        baseline_priority = baseline.split("## 통합 우선순위", 1)[1].split(
            "## 제한 사항", 1
        )[0].encode("utf-8")
        side = {
            "product": "full_game_side",
            "reason": "side_handicap_family_conflict",
        }
        handicap = {
            "product": "full_game_handicap",
            "reason": "side_handicap_family_conflict",
        }
        invalid_collections = (
            ("side only", [side]),
            ("handicap only", [handicap]),
            ("duplicate side", [side, side]),
            ("duplicate pair", [side, handicap, side, handicap]),
            (
                "extra wrong product",
                [
                    side,
                    handicap,
                    {
                        "product": "full_game_total",
                        "reason": "side_handicap_family_conflict",
                    },
                ],
            ),
            (
                "malformed approved extra",
                [side, handicap, {**side, "team_id": "NC"}],
            ),
            ("non-mapping extra", [side, handicap, "injected"]),
            (
                "unknown reason extra",
                [
                    side,
                    handicap,
                    {
                        "product": "full_game_total",
                        "reason": "unknown_comparison_reason",
                    },
                ],
            ),
            (
                "malformed mapping extra",
                [side, handicap, {"product": "full_game_side"}],
            ),
        )

        for label, rows in invalid_collections:
            with self.subTest(case=label):
                v2 = deepcopy(self.v2)
                v2["games"][self.early_game]["comparison"][
                    "integrated_priority_blocks"
                ] = rows

                rendered = render_confirmed_report(self.packet, self.v1, v2)
                priority = rendered.split("## 통합 우선순위", 1)[1].split(
                    "## 제한 사항", 1
                )[0].encode("utf-8")

                self.assertEqual(priority, baseline_priority)

    def test_unapproved_comparison_blocks_preserve_exact_v1_priority_bytes(self):
        baseline = render_confirmed_report(self.packet, self.v1, self.v2)
        baseline_priority = baseline.split("## 통합 우선순위", 1)[1].split(
            "## 제한 사항", 1
        )[0].encode("utf-8")

        for reason in (
            "starter_survival_uncertainty_gate",
            "weak_under_late_bullpen_tail_risk",
            "unknown_comparison_reason",
        ):
            with self.subTest(reason=reason):
                v2 = deepcopy(self.v2)
                v2["games"][self.early_game]["comparison"][
                    "integrated_priority_blocks"
                ] = [
                    {"product": "full_game_total", "reason": reason},
                    {"product": "full_game_side", "reason": reason},
                ]

                rendered = render_confirmed_report(self.packet, self.v1, v2)
                priority = rendered.split("## 통합 우선순위", 1)[1].split(
                    "## 제한 사항", 1
                )[0].encode("utf-8")

                self.assertEqual(priority, baseline_priority)

    def test_malformed_approved_comparison_blocks_preserve_exact_v1_priority_bytes(self):
        baseline = render_confirmed_report(self.packet, self.v1, self.v2)
        baseline_priority = baseline.split("## 통합 우선순위", 1)[1].split(
            "## 제한 사항", 1
        )[0].encode("utf-8")
        invalid_rows = (
            {
                "product": "full_game_total",
                "reason": "side_handicap_family_conflict",
            },
            {
                "product": "full_game_side",
                "reason": "side_handicap_family_conflict",
                "team_id": "NC",
            },
            {
                "product": ["full_game_side"],
                "reason": "side_handicap_family_conflict",
            },
            {
                "product": "full_game_side",
                "reason": ["side_handicap_family_conflict"],
            },
        )

        for row in invalid_rows:
            with self.subTest(row=row):
                v2 = deepcopy(self.v2)
                v2["games"][self.early_game]["comparison"][
                    "integrated_priority_blocks"
                ] = [row]

                rendered = render_confirmed_report(self.packet, self.v1, v2)
                priority = rendered.split("## 통합 우선순위", 1)[1].split(
                    "## 제한 사항", 1
                )[0].encode("utf-8")

                self.assertEqual(priority, baseline_priority)

    def test_v2_guardrail_block_removes_matching_v1_integrated_priority(self):
        v2 = deepcopy(self.v2)
        self._set_weak_under_block(v2)

        text = render_confirmed_report(self.packet, self.v1, v2)
        priority = text.split("## 통합 우선순위", 1)[1].split(
            "## 제한 사항", 1
        )[0]
        limitations = text.split("## 제한 사항", 1)[1]

        self.assertNotIn("8.5 언더", priority)
        self.assertIn("낮은 불펜 신뢰도와 근소한 언더", limitations)

    def test_v2_under_guard_does_not_remove_v1_over(self):
        v1 = deepcopy(self.v1)
        categorical = v1[self.early_game]["categorical"]
        categorical["totals"]["full_game"] = "over"
        categorical["priority_scores"][0]["selection"] = "8.5 오버"
        v2 = deepcopy(self.v2)
        self._set_weak_under_block(v2)

        text = render_confirmed_report(self.packet, v1, v2)
        priority = text.split("## 통합 우선순위", 1)[1].split(
            "## 제한 사항", 1
        )[0]

        self.assertIn("8.5 오버", priority)

    def test_v2_total_guard_does_not_remove_v1_under_at_different_line(self):
        v1 = deepcopy(self.v1)
        v1[self.early_game]["categorical"]["priority_scores"][0][
            "selection"
        ] = "9.5 언더"
        v2 = deepcopy(self.v2)
        self._set_weak_under_block(v2)

        text = render_confirmed_report(self.packet, v1, v2)
        priority = text.split("## 통합 우선순위", 1)[1].split(
            "## 제한 사항", 1
        )[0]

        self.assertIn("9.5 언더", priority)

    def test_v2_newcomer_side_guard_does_not_remove_opposite_v1_team(self):
        v1 = deepcopy(self.v1)
        categorical = v1[self.early_game]["categorical"]
        categorical["side"] = "SSG"
        categorical["run_line"] = {"team_id": "SSG", "line": 1.5}
        categorical["first_five"] = "SSG"
        categorical["priority_scores"] = [{
            "product": "full_game_side",
            "selection": "SSG 승",
            "score": 88,
        }]
        v2 = deepcopy(self.v2)
        self._set_newcomer_side_block(v2)

        text = render_confirmed_report(self.packet, v1, v2)
        priority = text.split("## 통합 우선순위", 1)[1].split(
            "## 제한 사항", 1
        )[0]

        self.assertIn("SSG 승", priority)

    def test_partial_newcomer_block_set_preserves_exact_v1_priority_bytes(self):
        baseline = self._priority_bytes(
            render_confirmed_report(self.packet, self.v1, self.v2)
        )
        v2 = deepcopy(self.v2)
        self._set_newcomer_context(v2)
        v2["games"][self.early_game]["market_evaluation"][
            "priority_blocks"
        ] = [self._newcomer_side_block()]

        rendered = render_confirmed_report(self.packet, self.v1, v2)

        self.assertEqual(self._priority_bytes(rendered), baseline)

    def test_complete_newcomer_block_set_filters_all_matching_v1_rows(self):
        v2 = deepcopy(self.v2)
        self._set_newcomer_side_block(v2)

        rendered = render_confirmed_report(self.packet, self.v1, v2)
        priority = self._priority_bytes(rendered).decode("utf-8")

        self.assertNotIn("NC 승", priority)
        self.assertNotIn("8.5 언더", priority)
        self.assertIn("NC -1.5", priority)

    def test_unknown_legacy_shaped_row_invalidates_complete_block_set(self):
        baseline = self._priority_bytes(
            render_confirmed_report(self.packet, self.v1, self.v2)
        )
        v2 = deepcopy(self.v2)
        self._set_newcomer_side_block(v2)
        v2["games"][self.early_game]["market_evaluation"][
            "priority_blocks"
        ].append(
            {
                **self._newcomer_side_block(),
                "reason": "unknown_legacy_reason",
            }
        )

        rendered = render_confirmed_report(self.packet, self.v1, v2)

        self.assertEqual(self._priority_bytes(rendered), baseline)

    def test_duplicate_legacy_row_invalidates_complete_block_set(self):
        baseline = self._priority_bytes(
            render_confirmed_report(self.packet, self.v1, self.v2)
        )
        v2 = deepcopy(self.v2)
        self._set_newcomer_side_block(v2)
        rows = v2["games"][self.early_game]["market_evaluation"][
            "priority_blocks"
        ]
        rows.append(deepcopy(rows[0]))

        rendered = render_confirmed_report(self.packet, self.v1, v2)

        self.assertEqual(self._priority_bytes(rendered), baseline)

    def test_mutually_exclusive_side_reason_pairs_disable_legacy_filtering(self):
        baseline = self._priority_bytes(
            render_confirmed_report(self.packet, self.v1, self.v2)
        )
        policy_missing = "side_priority_policy_missing"
        pending = "side_priority_calibration_pending"
        no_tie = "side_no_tie_probability_below_calibrated_minimum"
        gap = "side_win_probability_gap_below_calibrated_minimum"
        agreement_missing = "v1_v2_direction_agreement_missing"
        disagreement = "v1_v2_direction_disagreement"
        incompatible_pairs = (
            (policy_missing, pending),
            (policy_missing, no_tie),
            (policy_missing, gap),
            (policy_missing, agreement_missing),
            (policy_missing, disagreement),
            (pending, no_tie),
            (pending, gap),
            (pending, agreement_missing),
            (pending, disagreement),
            (agreement_missing, disagreement),
        )

        for reasons in incompatible_pairs:
            with self.subTest(reasons=reasons):
                v2 = deepcopy(self.v2)
                self._set_weak_under_block(v2)
                rows = v2["games"][self.early_game]["market_evaluation"][
                    "priority_blocks"
                ]
                rows.extend(self._side_priority_block(reason) for reason in reasons)

                rendered = render_confirmed_report(self.packet, self.v1, v2)

                self.assertEqual(self._priority_bytes(rendered), baseline)

    def test_valid_calibrated_side_reason_collection_keeps_legacy_filtering(self):
        v2 = deepcopy(self.v2)
        self._set_weak_under_block(v2)
        rows = v2["games"][self.early_game]["market_evaluation"][
            "priority_blocks"
        ]
        rows.extend(
            self._side_priority_block(reason)
            for reason in (
                "side_no_tie_probability_below_calibrated_minimum",
                "side_win_probability_gap_below_calibrated_minimum",
                "v1_v2_direction_agreement_missing",
            )
        )

        rendered = render_confirmed_report(self.packet, self.v1, v2)

        self.assertNotIn("8.5 언더", self._priority_bytes(rendered).decode())

    def test_linked_handicap_block_can_coexist_with_pending_side_reason(self):
        v2 = deepcopy(self.v2)
        self._set_weak_under_block(v2)
        game = v2["games"][self.early_game]
        self._set_market_handicap(game, selected_team="NC")
        game["market_evaluation"]["priority_blocks"].extend(
            [
                self._side_priority_block(
                    "side_priority_calibration_pending"
                ),
                {
                    "kind": "handicap",
                    "team_id": "NC",
                    "line": -1.5,
                    "reason": "linked_side_priority_ineligible",
                },
            ]
        )

        rendered = render_confirmed_report(self.packet, self.v1, v2)

        self.assertNotIn("8.5 언더", self._priority_bytes(rendered).decode())

    def test_side_priority_cannot_coexist_with_side_priority_block(self):
        baseline = self._priority_bytes(
            render_confirmed_report(self.packet, self.v1, self.v2)
        )
        v2 = deepcopy(self.v2)
        self._set_weak_under_block(v2)
        market = v2["games"][self.early_game]["market_evaluation"]
        market["priority_blocks"].append(
            self._side_priority_block("side_priority_calibration_pending")
        )
        side = market["products"]["full_game_side"]
        market["priorities"] = [
            {
                "kind": "side",
                "team_id": "NC",
                "probability": side["conditional_probabilities"]["away"],
                "raw_probability": side["probabilities"]["away"],
            }
        ]

        rendered = render_confirmed_report(self.packet, self.v1, v2)

        self.assertEqual(self._priority_bytes(rendered), baseline)

    def test_side_block_with_handicap_requires_linked_handicap_block(self):
        baseline = self._priority_bytes(
            render_confirmed_report(self.packet, self.v1, self.v2)
        )
        v2 = deepcopy(self.v2)
        self._set_weak_under_block(v2)
        game = v2["games"][self.early_game]
        self._set_market_handicap(game, selected_team="NC")
        game["market_evaluation"]["priority_blocks"].append(
            self._side_priority_block("side_priority_calibration_pending")
        )

        rendered = render_confirmed_report(self.packet, self.v1, v2)

        self.assertEqual(self._priority_bytes(rendered), baseline)

    def test_linked_handicap_block_cannot_coexist_with_handicap_priority(self):
        baseline = self._priority_bytes(
            render_confirmed_report(self.packet, self.v1, self.v2)
        )
        v2 = deepcopy(self.v2)
        self._set_weak_under_block(v2)
        game = v2["games"][self.early_game]
        self._set_market_handicap(game, selected_team="NC")
        market = game["market_evaluation"]
        market["priority_blocks"].extend(
            [
                self._side_priority_block(
                    "side_priority_calibration_pending"
                ),
                {
                    "kind": "handicap",
                    "team_id": "NC",
                    "line": -1.5,
                    "reason": "linked_side_priority_ineligible",
                },
            ]
        )
        displayed = market["products"]["full_game_handicap"][
            "displayed_selection"
        ]
        market["priorities"] = [
            {
                "kind": "handicap",
                "team_id": displayed["team_id"],
                "line": displayed["line"],
                "probability": displayed["selection_probability"],
            }
        ]

        rendered = render_confirmed_report(self.packet, self.v1, v2)

        self.assertEqual(self._priority_bytes(rendered), baseline)

    def test_overlapping_guardrails_preserve_every_reason(self):
        v2 = deepcopy(self.v2)
        self._set_weak_under_block(v2)
        self._set_newcomer_context(v2)
        v2["games"][self.early_game]["market_evaluation"][
            "priority_blocks"
        ].extend(
            [
                self._newcomer_side_block(),
                self._newcomer_total_block(),
            ]
        )

        text = render_confirmed_report(self.packet, self.v1, v2)
        limitations = text.split("## 제한 사항", 1)[1]

        self.assertIn("낮은 불펜 신뢰도와 근소한 언더", limitations)
        self.assertIn("소표본 선발의 이닝·구종 표본", limitations)

    def test_forged_weak_under_block_without_causal_support_preserves_v1_bytes(self):
        baseline = self._priority_bytes(
            render_confirmed_report(self.packet, self.v1, self.v2)
        )
        v2 = deepcopy(self.v2)
        game = v2["games"][self.early_game]
        game["market_evaluation"]["products"]["full_game_total"][
            "probabilities"
        ] = {"under": 0.40, "over": 0.60, "push": 0.0}
        game["market_evaluation"]["priority_blocks"] = [
            self._weak_under_block()
        ]

        rendered = render_confirmed_report(self.packet, self.v1, v2)

        self.assertEqual(self._priority_bytes(rendered), baseline)

    def test_projection_mismatched_weak_under_preserves_v1_bytes(self):
        baseline = self._priority_bytes(
            render_confirmed_report(self.packet, self.v1, self.v2)
        )
        v2 = deepcopy(self.v2)
        self._set_weak_under_block(v2)
        game = v2["games"][self.early_game]
        game["baseball_projection"]["winner_summary"] = {
            "home_win_probability": 0.30,
            "away_win_probability": 0.60,
            "tie_probability": 0.10,
        }
        game["baseball_projection"]["score_summary"] = {
            "full_game_total": {"mean": 12.0, "stddev": 2.0}
        }

        self.assertEqual(
            game["market_evaluation"]["products"]["full_game_total"][
                "probabilities"
            ],
            {"under": 0.53, "over": 0.47, "push": 0.0},
        )
        rendered = render_confirmed_report(self.packet, self.v1, v2)

        self.assertEqual(self._priority_bytes(rendered), baseline)

    def test_invalid_projection_inputs_preserve_v1_priority_bytes(self):
        baseline = self._priority_bytes(
            render_confirmed_report(self.packet, self.v1, self.v2)
        )
        cases = ("malformed draws", "missing total spread")
        for label in cases:
            with self.subTest(label=label):
                v2 = deepcopy(self.v2)
                self._set_newcomer_context(v2)
                game = v2["games"][self.early_game]
                projection = game["baseball_projection"]
                if label == "malformed draws":
                    projection["draw_count"] = 10000
                    projection["draws"] = [
                        {
                            "first_home": 1,
                            "first_away": 3,
                            "full_home": 3,
                            "full_away": 5,
                        },
                        {
                            "first_home": 3,
                            "full_home": 5,
                            "full_away": 3,
                        },
                    ]
                else:
                    projection["score_summary"]["full_game_total"] = {
                        "mean": 8.0
                    }
                market = self._install_producer_market(game)
                reasons = {
                    (row["kind"], row.get("segment"), row["reason"])
                    for row in market["priority_blocks"]
                }
                self.assertIn(
                    (
                        "side",
                        "full_game",
                        "newcomer_starter_sample_gate",
                    ),
                    reasons,
                )
                self.assertIn(
                    (
                        "total",
                        "full_game",
                        "newcomer_starter_sample_gate",
                    ),
                    reasons,
                )

                rendered = render_confirmed_report(
                    self.packet, self.v1, v2
                )

                self.assertEqual(self._priority_bytes(rendered), baseline)

    def test_numeric_overflow_preserves_v1_priority_bytes(self):
        baseline = self._priority_bytes(
            render_confirmed_report(self.packet, self.v1, self.v2)
        )
        v2 = deepcopy(self.v2)
        self._set_newcomer_context(v2)
        game = v2["games"][self.early_game]
        market = self._install_producer_market(game)
        self.assertIn(
            self._newcomer_total_block(),
            market["priority_blocks"],
        )
        game["baseball_projection"]["winner_summary"][
            "home_win_probability"
        ] = 10**400

        rendered = render_confirmed_report(self.packet, self.v1, v2)

        self.assertEqual(self._priority_bytes(rendered), baseline)
        self.assertNotIn("소표본 선발의 이닝·구종 표본", rendered)

    def test_draw_arithmetic_overflow_preserves_v1_priority_bytes(self):
        baseline = self._priority_bytes(
            render_confirmed_report(self.packet, self.v1, self.v2)
        )
        v2 = deepcopy(self.v2)
        self._set_newcomer_context(v2)
        game = v2["games"][self.early_game]
        market = self._install_producer_market(game)
        self.assertIn(
            self._newcomer_total_block(),
            market["priority_blocks"],
        )
        projection = game["baseball_projection"]
        rows = [(0, 0, 10**400, 10**400)] * 10000
        projection.update(
            {
                "draw_count": len(rows),
                "draws": rows,
                "draw_hash": _canonical_draw_hash(rows),
                "winner_summary": {
                    "home_win_probability": 0.0,
                    "away_win_probability": 0.0,
                    "tie_probability": 1.0,
                },
                "score_summary": {
                    "full_game_total": {"mean": 0.0, "stddev": 0.0}
                },
            }
        )
        for segment in ("full_game", "first_five"):
            projection[segment].update(
                {
                    "home_win_probability": 0.0,
                    "away_win_probability": 0.0,
                    "tie_probability": 1.0,
                }
            )

        rendered = render_confirmed_report(self.packet, self.v1, v2)

        self.assertEqual(self._priority_bytes(rendered), baseline)
        self.assertNotIn("소표본 선발의 이닝·구종 표본", rendered)

    def test_expected_product_arithmetic_overflow_preserves_v1_priority_bytes(self):
        v1 = deepcopy(self.v1)
        categorical = v1[self.early_game]["categorical"]
        categorical["side"] = "SSG"
        categorical["run_line"] = {"team_id": "SSG", "line": 1.5}
        for row in categorical["priority_scores"]:
            if row["product"] == "full_game_side":
                row["selection"] = "SSG 승"
            elif row["product"] == "full_game_handicap":
                row["selection"] = "SSG +1.5"
        baseline = self._priority_bytes(
            render_confirmed_report(self.packet, v1, self.v2)
        )
        v2 = deepcopy(self.v2)
        self._set_newcomer_context(v2)
        game = v2["games"][self.early_game]
        game["priority_context"]["starter_sample"] = {
            "home": {
                "outs": 24,
                "pitch_mix_opportunities": 80,
                "exit_opportunities": 1,
                "exit_history_available": True,
            },
            "away": {
                "outs": 90,
                "pitch_mix_opportunities": 320,
                "exit_opportunities": 5,
                "exit_history_available": True,
            },
        }
        game["market_evaluation"]["threshold_snapshot"] = {
            "side": {"team_id": "NC"},
            "full_game_handicap": {"team_id": "NC", "line": -1.5},
        }
        projection = game["baseball_projection"]
        rows = [(0, 0, 10**400, 10**400)] * 10000
        projection.update(
            {
                "draw_count": len(rows),
                "draws": rows,
                "draw_hash": _canonical_draw_hash(rows),
                "winner_summary": {
                    "home_win_probability": 0.0,
                    "away_win_probability": 0.0,
                    "tie_probability": 1.0,
                },
                "margin_summary": {
                    "mean": 0.0,
                    "percentiles": {"p10": 0.0, "p90": 0.0},
                },
            }
        )
        for segment in ("full_game", "first_five"):
            projection[segment].update(
                {
                    "home_win_probability": 0.0,
                    "away_win_probability": 0.0,
                    "tie_probability": 1.0,
                }
            )
        market = self._install_producer_market(game)
        self.assertIn(
            {
                "kind": "side",
                "segment": "full_game",
                "team_id": "SSG",
                "reason": "newcomer_starter_sample_gate",
            },
            market["priority_blocks"],
        )
        self.assertIn(
            {
                "kind": "handicap",
                "segment": "full_game",
                "team_id": "SSG",
                "line": 1.5,
                "reason": "newcomer_starter_sample_gate",
            },
            market["priority_blocks"],
        )

        rendered = render_confirmed_report(self.packet, v1, v2)

        self.assertEqual(self._priority_bytes(rendered), baseline)
        self.assertNotIn("소표본 선발의 이닝·구종 표본", rendered)

    def test_mismatched_draw_hash_preserves_v1_priority_bytes(self):
        baseline = self._priority_bytes(
            render_confirmed_report(self.packet, self.v1, self.v2)
        )
        v2 = deepcopy(self.v2)
        self._set_newcomer_context(v2)
        game = v2["games"][self.early_game]
        projection = game["baseball_projection"]
        producer_rows = [
            *((2, 1, 4, 3) for _ in range(3600)),
            *((2, 1, 5, 3) for _ in range(3600)),
            *((2, 1, 5, 4) for _ in range(2400)),
            *((2, 1, 6, 4) for _ in range(2400)),
        ]
        adversarial_rows = [
            *((2, 1, 4, 2) for _ in range(1300)),
            *((2, 1, 5, 3) for _ in range(5900)),
            *((2, 1, 5, 4) for _ in range(4100)),
            *((2, 1, 6, 5) for _ in range(700)),
        ]
        projection.update(
            {
                "draw_count": len(producer_rows),
                "draws": producer_rows,
                "draw_hash": _canonical_draw_hash(producer_rows),
                "winner_summary": {
                    "home_win_probability": 1.0,
                    "away_win_probability": 0.0,
                    "tie_probability": 0.0,
                },
                "score_summary": {
                    "full_game_total": {"mean": 8.3, "stddev": 1.1}
                },
            }
        )
        for segment in ("full_game", "first_five"):
            projection[segment].update(
                {
                    "home_win_probability": 1.0,
                    "away_win_probability": 0.0,
                    "tie_probability": 0.0,
                }
            )
        market = self._install_producer_market(game)
        self.assertIn(
            self._newcomer_total_block(),
            market["priority_blocks"],
        )
        self.assertEqual(
            market["products"]["full_game_total"]["probabilities"],
            {"under": 0.6, "over": 0.4, "push": 0.0},
        )
        self.assertNotEqual(
            self._priority_bytes(
                render_confirmed_report(self.packet, self.v1, v2)
            ),
            baseline,
        )

        projection["draws"] = adversarial_rows
        self.assertNotEqual(
            projection["draw_hash"],
            _canonical_draw_hash(adversarial_rows),
        )
        adversarial_market = market_module.translate_thresholds(
            projection,
            game["market_evaluation"]["threshold_snapshot"],
            priority_context=game["priority_context"],
        )
        self.assertEqual(
            adversarial_market["products"]["full_game_total"][
                "probabilities"
            ],
            market["products"]["full_game_total"]["probabilities"],
        )

        rendered = render_confirmed_report(self.packet, self.v1, v2)

        self.assertEqual(self._priority_bytes(rendered), baseline)
        self.assertNotIn("소표본 선발의 이닝·구종 표본", rendered)

    def test_impossible_cumulative_draw_scores_preserve_v1_priority_bytes(self):
        baseline = self._priority_bytes(
            render_confirmed_report(self.packet, self.v1, self.v2)
        )
        v2 = deepcopy(self.v2)
        self._set_newcomer_context(v2)
        game = v2["games"][self.early_game]
        projection = game["baseball_projection"]
        rows = [(3, 1, 2, 1)] * 10000
        projection.update(
            {
                "draw_count": len(rows),
                "draws": rows,
                "draw_hash": _canonical_draw_hash(rows),
                "winner_summary": {
                    "home_win_probability": 1.0,
                    "away_win_probability": 0.0,
                    "tie_probability": 0.0,
                },
                "score_summary": {
                    "full_game_total": {"mean": 3.0, "stddev": 0.0}
                },
            }
        )
        for segment in ("full_game", "first_five"):
            projection[segment].update(
                {
                    "home_win_probability": 1.0,
                    "away_win_probability": 0.0,
                    "tie_probability": 0.0,
                }
            )
        market = self._install_producer_market(game)
        self.assertIn(
            self._newcomer_total_block(),
            market["priority_blocks"],
        )

        rendered = render_confirmed_report(self.packet, self.v1, v2)

        self.assertEqual(self._priority_bytes(rendered), baseline)
        self.assertNotIn("소표본 선발의 이닝·구종 표본", rendered)

    def test_hidden_first_five_tie_reversal_preserves_v1_priority_bytes(self):
        v1 = deepcopy(self.v1)
        first_five = next(
            row
            for row in v1[self.early_game]["categorical"][
                "priority_scores"
            ]
            if row["product"] == "first_five_side"
        )
        first_five["selection"] = "NC 5이닝 승"
        baseline = self._priority_bytes(
            render_confirmed_report(self.packet, v1, self.v2)
        )
        v2 = deepcopy(self.v2)
        self._set_newcomer_context(v2)
        game = v2["games"][self.early_game]
        projection = game["baseball_projection"]
        rows = [
            *((3, 1, 6, 4) for _ in range(5000)),
            *((1, 3, 6, 4) for _ in range(5000)),
        ]
        projection.update(
            {
                "draw_count": len(rows),
                "draws": rows,
                "draw_hash": _canonical_draw_hash(rows),
                "winner_summary": {
                    "home_win_probability": 1.0,
                    "away_win_probability": 0.0,
                    "tie_probability": 0.0,
                },
                "score_summary": {
                    "full_game_total": {"mean": 10.0, "stddev": 0.0}
                },
            }
        )
        projection["full_game"].update(
            {
                "home_win_probability": 1.0,
                "away_win_probability": 0.0,
                "tie_probability": 0.0,
            }
        )
        projection["first_five"].update(
            {
                "home_win_probability": 0.4999996,
                "away_win_probability": 0.5000004,
                "tie_probability": 0.0,
            }
        )
        market = self._install_producer_market(game)
        self.assertIn(
            {
                "kind": "side",
                "segment": "first_five",
                "team_id": "NC",
                "reason": "newcomer_starter_sample_gate",
            },
            market["priority_blocks"],
        )

        rendered = render_confirmed_report(self.packet, v1, v2)

        self.assertEqual(self._priority_bytes(rendered), baseline)
        self.assertNotIn("소표본 선발의 이닝·구종 표본", rendered)

    def test_causally_rejected_shadow_block_is_not_rendered(self):
        reason = "starter_survival_uncertainty_gate"
        label = "선발 생존 우위가 불확실해 우선순위 제외"
        evidence = self._starter_survival_evidence()
        evidence["home"]["exit_before_5"] = 0.10
        evidence["away"]["exit_before_5"] = 0.90
        v2 = self._v2_with_shadow_block(
            reason,
            {
                "kind": "side",
                "segment": "first_five",
                "team_id": "SSG",
            },
            evidence_key="starter_survival",
            evidence=evidence,
        )
        game = v2["games"][self.early_game]
        forged = deepcopy(
            game["market_evaluation"]["priority_blocks"][0]
        )
        projection = game["baseball_projection"]
        projection["winner_summary"] = {
            "home_win_probability": 0.30,
            "away_win_probability": 0.60,
            "tie_probability": 0.10,
        }
        projection["score_summary"] = {
            "full_game_total": {
                "mean": 8.42473013790017,
                "stddev": 1.0,
            }
        }
        thresholds = deepcopy(
            game["market_evaluation"]["threshold_snapshot"]
        )
        market = market_module.translate_thresholds(
            projection,
            thresholds,
            priority_context=game["priority_context"],
        )
        snapshot = market_module.normalize_thresholds(thresholds)
        market["threshold_snapshot"] = thresholds
        market["provenance"] = dict(snapshot.provenance)
        self.assertNotIn(forged, market["priority_blocks"])
        market["priority_blocks"].append(forged)
        game["market_evaluation"] = market
        self._bind_shadow_products(game, market["priority_blocks"])

        with self.assertRaisesRegex(
            market_module.MarketThresholdError,
            "complete causal set",
        ):
            market_module.validated_integrated_market_evaluation(
                market,
                projection,
                game["priority_context"],
            )

        rendered = render_confirmed_report(self.packet, self.v1, v2)
        limitations = rendered.split("## 제한 사항", 1)[1]

        self.assertNotIn(label, limitations)

    def test_cached_reprice_matches_fresh_weak_under_causal_filtering(self):
        fresh = deepcopy(self.v2)
        self._set_weak_under_block(fresh)
        fresh_game = fresh["games"][self.early_game]
        fresh_priority = self._priority_bytes(
            render_confirmed_report(self.packet, self.v1, fresh)
        )
        translated_market = {
            key: deepcopy(value)
            for key, value in fresh_game["market_evaluation"].items()
            if key not in {"provenance", "threshold_snapshot"}
        }
        cached_seed = deepcopy(fresh_game)
        cached_seed["provenance"] = {"threshold_hash": "stale"}

        with patch.object(
            orchestrator_module,
            "translate_thresholds",
            return_value=translated_market,
        ):
            repriced = orchestrator_module.reprice_cached_v2_game(
                cached_seed,
                deepcopy(
                    fresh_game["market_evaluation"]["threshold_snapshot"]
                ),
                priority_policy={},
                priority_context=deepcopy(fresh_game["priority_context"]),
            )

        cached = deepcopy(fresh)
        cached["games"][self.early_game] = repriced
        cached_priority = self._priority_bytes(
            render_confirmed_report(self.packet, self.v1, cached)
        )

        self.assertEqual(
            repriced["market_evaluation"]["provenance"],
            fresh_game["market_evaluation"]["provenance"],
        )
        self.assertEqual(cached_priority, fresh_priority)
        self.assertNotIn("8.5 언더", cached_priority.decode("utf-8"))

    def test_partial_or_unavailable_market_cannot_authorize_legacy_filter(self):
        baseline = self._priority_bytes(
            render_confirmed_report(self.packet, self.v1, self.v2)
        )
        for status in ("partial", "unavailable"):
            with self.subTest(status=status):
                v2 = deepcopy(self.v2)
                self._set_weak_under_block(v2)
                v2["games"][self.early_game]["market_evaluation"][
                    "status"
                ] = status

                rendered = render_confirmed_report(self.packet, self.v1, v2)

                self.assertEqual(self._priority_bytes(rendered), baseline)

    def test_inconsistent_market_unavailability_preserves_v1_bytes(self):
        baseline = self._priority_bytes(
            render_confirmed_report(self.packet, self.v1, self.v2)
        )
        v2 = deepcopy(self.v2)
        self._set_weak_under_block(v2)
        v2["games"][self.early_game]["market_evaluation"][
            "unavailable_products"
        ]["full_game_total"] = "full_game_total_threshold_missing"

        rendered = render_confirmed_report(self.packet, self.v1, v2)

        self.assertEqual(self._priority_bytes(rendered), baseline)

    def test_missing_threshold_snapshot_preserves_v1_bytes(self):
        baseline = self._priority_bytes(
            render_confirmed_report(self.packet, self.v1, self.v2)
        )
        v2 = deepcopy(self.v2)
        self._set_weak_under_block(v2)
        del v2["games"][self.early_game]["market_evaluation"][
            "threshold_snapshot"
        ]

        rendered = render_confirmed_report(self.packet, self.v1, v2)

        self.assertEqual(self._priority_bytes(rendered), baseline)

    def test_unsupported_guardrail_row_disables_all_legacy_filtering(self):
        baseline = self._priority_bytes(
            render_confirmed_report(self.packet, self.v1, self.v2)
        )
        v2 = deepcopy(self.v2)
        self._set_weak_under_block(v2)
        v2["games"][self.early_game]["market_evaluation"][
            "priority_blocks"
        ].append({"reason": "run_conversion_gate_failed"})

        rendered = render_confirmed_report(self.packet, self.v1, v2)

        self.assertEqual(self._priority_bytes(rendered), baseline)

    def test_valid_causal_legacy_blocks_filter_only_matching_v1_rows(self):
        v2 = deepcopy(self.v2)
        self._set_weak_under_block(v2)
        self._set_newcomer_context(v2)
        v2["games"][self.early_game]["market_evaluation"][
            "priority_blocks"
        ].extend(
            [self._newcomer_side_block(), self._newcomer_total_block()]
        )

        rendered = render_confirmed_report(self.packet, self.v1, v2)
        priority = rendered.split("## 통합 우선순위", 1)[1].split(
            "## 제한 사항", 1
        )[0]

        self.assertNotIn("8.5 언더", priority)
        self.assertNotIn("NC 승", priority)
        self.assertIn("NC -1.5", priority)

    def test_malformed_raw_market_block_collection_preserves_v1_bytes(self):
        baseline = self._priority_bytes(
            render_confirmed_report(self.packet, self.v1, self.v2)
        )
        v2 = deepcopy(self.v2)
        self._set_weak_under_block(v2)
        v2["games"][self.early_game]["market_evaluation"][
            "priority_blocks"
        ].append("injected")

        rendered = render_confirmed_report(self.packet, self.v1, v2)

        self.assertEqual(self._priority_bytes(rendered), baseline)

    def test_v2_shadow_guardrails_are_korean_diagnostics_only(self):
        baseline = render_confirmed_report(self.packet, self.v1, self.v2)
        baseline_priority = baseline.split("## 통합 우선순위", 1)[1].split(
            "## 제한 사항", 1
        )[0]
        cases = (
            (
                "starter_survival_uncertainty_gate",
                "선발 생존 우위가 불확실해 우선순위 제외",
                "5이닝 승패 · 팀 SSG",
            ),
            (
                "weak_under_late_bullpen_tail_risk",
                "후반 불펜 꼬리 위험과 근소한 언더가 겹쳐 우선순위 제외",
                "풀게임 언더오버 · 방향 언더 · 기준선 8.5",
            ),
        )

        for reason, label, scope in cases:
            with self.subTest(reason=reason):
                v2 = deepcopy(self.v2)
                game = v2["games"][self.early_game]
                if reason == "starter_survival_uncertainty_gate":
                    evidence = self._starter_survival_evidence()
                    evidence["home"]["exit_before_5"] = 0.40
                    evidence["away"]["exit_before_5"] = 0.42
                    game["priority_context"]["starter_survival"] = evidence
                    game["priority_context"]["bullpen_tail_risk"] = {
                        "home": {
                            "risk": 0.30,
                            "variance_weight": 0.45,
                            "effective_sigma": 0.135,
                        },
                        "away": {
                            "risk": 0.10,
                            "variance_weight": 0.45,
                            "effective_sigma": 0.045,
                        },
                    }
                else:
                    evidence = self._starter_survival_evidence()
                    evidence["home"]["uncertainty"] = 0.10
                    evidence["away"]["uncertainty"] = 0.10
                    game["priority_context"]["starter_survival"] = evidence
                market = self._install_producer_market(game)
                self.assertIn(
                    reason,
                    {row["reason"] for row in market["priority_blocks"]},
                )

                text = render_confirmed_report(self.packet, self.v1, v2)
                priority = text.split("## 통합 우선순위", 1)[1].split(
                    "## 제한 사항", 1
                )[0]
                limitations = text.split("## 제한 사항", 1)[1]

                self.assertEqual(priority, baseline_priority)
                self.assertEqual(text.count(label), 1)
                self.assertIn(f"{scope}: {label}", limitations)
                self.assertNotIn(reason, text)

    def test_shadow_diagnostic_team_id_rejects_markdown_injection(self):
        remote_url = "https://remote.invalid/pixel.png"
        rendered = ""
        v2 = self._v2_with_shadow_block(
            "starter_survival_uncertainty_gate",
            {
                "kind": "side",
                "segment": "full_game",
                "team_id": f"SSG\n![remote]({remote_url})",
            },
            evidence_key="starter_survival",
            evidence=self._starter_survival_evidence(),
        )

        with self.assertRaisesRegex(ValueError, "diagnostic block"):
            rendered = render_confirmed_report(self.packet, self.v1, v2)

        self.assertNotIn(remote_url, rendered)

    def test_shadow_diagnostic_team_id_accepts_canonical_colon(self):
        v2 = deepcopy(self.v2)
        game = v2["games"][self.early_game]
        game["baseball_projection"]["full_game"]["away_team"] = "KBO:NC"
        game["baseball_projection"]["first_five"]["away_team"] = "KBO:NC"
        game["market_evaluation"]["threshold_snapshot"]["side"] = {
            "team_id": "KBO:NC"
        }
        self._install_producer_market(game)
        product = game["comparison"]["products"]["full_game_side"]
        product["selection"] = "KBO:NC 승"
        product["team_id"] = "KBO:NC"

        try:
            text = render_confirmed_report(self.packet, self.v1, v2)
        except ValueError as error:
            self.fail(f"canonical StableId with colon was rejected: {error}")

        self.assertIn("팀 KBO:NC", text)

    def test_shadow_diagnostic_blocks_bind_to_available_displayed_products(self):
        reason = "starter_survival_uncertainty_gate"
        base = self._v2_with_shadow_block(
            reason,
            {
                "kind": "handicap",
                "segment": "full_game",
                "team_id": "NC",
                "line": -1.5,
            },
            evidence_key="starter_survival",
            evidence=self._starter_survival_evidence(),
        )
        cases = []

        missing_product = deepcopy(base)
        del missing_product["games"][self.early_game]["comparison"]["products"][
            "full_game_handicap"
        ]
        cases.append(("missing product", missing_product))

        unavailable_product = deepcopy(base)
        unavailable_product["games"][self.early_game]["comparison"]["products"][
            "full_game_handicap"
        ]["available"] = False
        cases.append(("unavailable product", unavailable_product))

        missing_limitation = deepcopy(base)
        missing_limitation["games"][self.early_game]["comparison"]["products"][
            "full_game_handicap"
        ]["limitations"] = []
        cases.append(("missing limitation", missing_limitation))

        wrong_team = deepcopy(base)
        wrong_team["games"][self.early_game]["comparison"]["products"][
            "full_game_handicap"
        ].update(selection="SSG +1.5", team_id="SSG", line=1.5)
        cases.append(("wrong displayed team", wrong_team))

        wrong_line = deepcopy(base)
        wrong_line["games"][self.early_game]["comparison"]["products"][
            "full_game_handicap"
        ].update(selection="NC -1.5", team_id="NC", line=1.5)
        cases.append(("wrong authoritative line", wrong_line))

        for label, v2 in cases:
            with self.subTest(label=label):
                with self.assertRaisesRegex(ValueError, "diagnostic block"):
                    render_confirmed_report(self.packet, self.v1, v2)

    def test_shadow_total_block_rejects_mismatched_displayed_line(self):
        v2 = self._v2_with_shadow_block(
            "weak_under_late_bullpen_tail_risk",
            {
                "kind": "total",
                "segment": "full_game",
                "direction": "under",
                "line": 9.5,
            },
            evidence_key="bullpen_tail_risk",
            evidence=self._bullpen_tail_risk_evidence(),
        )

        with self.assertRaisesRegex(ValueError, "diagnostic block"):
            render_confirmed_report(self.packet, self.v1, v2)

    def test_shadow_diagnostic_blocks_require_exact_approved_shapes(self):
        valid_cases = (
            (
                "starter_survival_uncertainty_gate",
                {
                    "kind": "side",
                    "segment": "full_game",
                    "team_id": "NC",
                },
                "starter_survival",
                self._starter_survival_evidence(),
            ),
            (
                "starter_survival_uncertainty_gate",
                {
                    "kind": "side",
                    "segment": "first_five",
                    "team_id": "SSG",
                },
                "starter_survival",
                self._starter_survival_evidence(),
            ),
            (
                "starter_survival_uncertainty_gate",
                {
                    "kind": "handicap",
                    "segment": "full_game",
                    "team_id": "NC",
                    "line": -1.5,
                },
                "starter_survival",
                self._starter_survival_evidence(),
            ),
            (
                "weak_under_late_bullpen_tail_risk",
                {
                    "kind": "total",
                    "segment": "full_game",
                    "direction": "under",
                    "line": 8.5,
                },
                "bullpen_tail_risk",
                self._bullpen_tail_risk_evidence(),
            ),
        )
        for reason, block, evidence_key, evidence in valid_cases:
            with self.subTest(valid=(reason, block)):
                render_confirmed_report(
                    self.packet,
                    self.v1,
                    self._v2_with_shadow_block(
                        reason,
                        block,
                        evidence_key=evidence_key,
                        evidence=evidence,
                    ),
                )

        invalid_cases = (
            (
                "starter missing team",
                "starter_survival_uncertainty_gate",
                {"kind": "side", "segment": "full_game"},
                "starter_survival",
                self._starter_survival_evidence(),
            ),
            (
                "starter extra field",
                "starter_survival_uncertainty_gate",
                {
                    "kind": "side",
                    "segment": "full_game",
                    "team_id": "NC",
                    "unexpected": "value",
                },
                "starter_survival",
                self._starter_survival_evidence(),
            ),
            (
                "starter wrong side segment",
                "starter_survival_uncertainty_gate",
                {
                    "kind": "side",
                    "segment": "extra_innings",
                    "team_id": "NC",
                },
                "starter_survival",
                self._starter_survival_evidence(),
            ),
            (
                "starter wrong handicap segment",
                "starter_survival_uncertainty_gate",
                {
                    "kind": "handicap",
                    "segment": "first_five",
                    "team_id": "NC",
                    "line": -1.5,
                },
                "starter_survival",
                self._starter_survival_evidence(),
            ),
            (
                "starter unsupported handicap",
                "starter_survival_uncertainty_gate",
                {
                    "kind": "handicap",
                    "segment": "full_game",
                    "team_id": "NC",
                    "line": -2.5,
                },
                "starter_survival",
                self._starter_survival_evidence(),
            ),
            (
                "starter nonfinite handicap",
                "starter_survival_uncertainty_gate",
                {
                    "kind": "handicap",
                    "segment": "full_game",
                    "team_id": "NC",
                    "line": float("nan"),
                },
                "starter_survival",
                self._starter_survival_evidence(),
            ),
            (
                "starter unknown team",
                "starter_survival_uncertainty_gate",
                {
                    "kind": "side",
                    "segment": "full_game",
                    "team_id": "THIRD",
                },
                "starter_survival",
                self._starter_survival_evidence(),
            ),
            (
                "starter gfm team",
                "starter_survival_uncertainty_gate",
                {
                    "kind": "side",
                    "segment": "full_game",
                    "team_id": "SSG|remote",
                },
                "starter_survival",
                self._starter_survival_evidence(),
            ),
            (
                "weak under missing line",
                "weak_under_late_bullpen_tail_risk",
                {
                    "kind": "total",
                    "segment": "full_game",
                    "direction": "under",
                },
                "bullpen_tail_risk",
                self._bullpen_tail_risk_evidence(),
            ),
            (
                "weak under extra field",
                "weak_under_late_bullpen_tail_risk",
                {
                    "kind": "total",
                    "segment": "full_game",
                    "direction": "under",
                    "line": 8.5,
                    "unexpected": "value",
                },
                "bullpen_tail_risk",
                self._bullpen_tail_risk_evidence(),
            ),
            (
                "weak under wrong direction",
                "weak_under_late_bullpen_tail_risk",
                {
                    "kind": "total",
                    "segment": "full_game",
                    "direction": "over",
                    "line": 8.5,
                },
                "bullpen_tail_risk",
                self._bullpen_tail_risk_evidence(),
            ),
            (
                "weak under wrong kind",
                "weak_under_late_bullpen_tail_risk",
                {
                    "kind": "side",
                    "segment": "full_game",
                    "direction": "under",
                    "line": 8.5,
                },
                "bullpen_tail_risk",
                self._bullpen_tail_risk_evidence(),
            ),
            (
                "weak under wrong segment",
                "weak_under_late_bullpen_tail_risk",
                {
                    "kind": "total",
                    "segment": "first_five",
                    "direction": "under",
                    "line": 8.5,
                },
                "bullpen_tail_risk",
                self._bullpen_tail_risk_evidence(),
            ),
            (
                "weak under nonpositive line",
                "weak_under_late_bullpen_tail_risk",
                {
                    "kind": "total",
                    "segment": "full_game",
                    "direction": "under",
                    "line": 0.0,
                },
                "bullpen_tail_risk",
                self._bullpen_tail_risk_evidence(),
            ),
            (
                "weak under nonfinite line",
                "weak_under_late_bullpen_tail_risk",
                {
                    "kind": "total",
                    "segment": "full_game",
                    "direction": "under",
                    "line": float("inf"),
                },
                "bullpen_tail_risk",
                self._bullpen_tail_risk_evidence(),
            ),
        )
        for label, reason, block, evidence_key, evidence in invalid_cases:
            with self.subTest(label=label):
                with self.assertRaisesRegex(ValueError, "diagnostic block"):
                    render_confirmed_report(
                        self.packet,
                        self.v1,
                        self._v2_with_shadow_block(
                            reason,
                            block,
                            evidence_key=evidence_key,
                            evidence=evidence,
                        ),
                    )

    def test_starter_shadow_guardrail_requires_exact_valid_evidence(self):
        reason = "starter_survival_uncertainty_gate"
        block = {
            "kind": "side",
            "segment": "first_five",
            "team_id": "SSG",
        }
        valid = self._starter_survival_evidence()
        wrong_sides = {"home": deepcopy(valid["home"])}
        wrong_fields = deepcopy(valid)
        wrong_fields["home"]["unexpected"] = 0.0
        invalid_outs = deepcopy(valid)
        invalid_outs["away"]["expected_outs"] = 27.0001
        invalid_exit = deepcopy(valid)
        invalid_exit["home"]["exit_before_5"] = float("nan")
        invalid_uncertainty = deepcopy(valid)
        invalid_uncertainty["away"]["uncertainty"] = -0.01

        for label, evidence in (
            ("missing", None),
            ("wrong sides", wrong_sides),
            ("wrong fields", wrong_fields),
            ("outs out of range", invalid_outs),
            ("nonfinite exit", invalid_exit),
            ("negative uncertainty", invalid_uncertainty),
        ):
            with self.subTest(label=label):
                v2 = self._v2_with_shadow_block(
                    reason,
                    block,
                    evidence_key="starter_survival",
                    evidence=evidence,
                )

                with self.assertRaisesRegex(
                    ValueError, "starter survival evidence"
                ):
                    render_confirmed_report(self.packet, self.v1, v2)

    def test_bullpen_tail_shadow_guardrail_requires_exact_valid_evidence(self):
        reason = "weak_under_late_bullpen_tail_risk"
        block = {
            "kind": "total",
            "segment": "full_game",
            "direction": "under",
            "line": 8.5,
        }
        valid = self._bullpen_tail_risk_evidence()
        wrong_sides = {"away": deepcopy(valid["away"])}
        wrong_fields = deepcopy(valid)
        wrong_fields["home"]["unexpected"] = 0.0
        invalid_risk = deepcopy(valid)
        invalid_risk["away"]["risk"] = 1.0001
        invalid_weight = deepcopy(valid)
        invalid_weight["home"]["variance_weight"] = float("inf")
        invalid_sigma = deepcopy(valid)
        invalid_sigma["home"]["effective_sigma"] = 0.5

        for label, evidence in (
            ("missing", None),
            ("wrong sides", wrong_sides),
            ("wrong fields", wrong_fields),
            ("risk out of range", invalid_risk),
            ("nonfinite weight", invalid_weight),
            ("mismatched sigma", invalid_sigma),
        ):
            with self.subTest(label=label):
                v2 = self._v2_with_shadow_block(
                    reason,
                    block,
                    evidence_key="bullpen_tail_risk",
                    evidence=evidence,
                )

                with self.assertRaisesRegex(
                    ValueError, "bullpen tail risk evidence"
                ):
                    render_confirmed_report(self.packet, self.v1, v2)

    def test_current_shadow_evidence_is_required_without_shadow_reason(self):
        render_confirmed_report(self.packet, self.v1, self.v2)

        for evidence_key, message in (
            ("starter_survival", "starter survival evidence"),
            ("bullpen_tail_risk", "bullpen tail risk evidence"),
        ):
            with self.subTest(evidence_key=evidence_key):
                v2 = deepcopy(self.v2)
                del v2["games"][self.early_game]["priority_context"][evidence_key]
                with self.assertRaisesRegex(ValueError, message):
                    render_confirmed_report(self.packet, self.v1, v2)

    def test_legacy_guardrail_artifact_with_existing_blocks_remains_reportable(self):
        v2 = deepcopy(self.v2)
        legacy_policy = {
            "minimum_bullpen_confidence": 0.20,
            "weak_under_edge_ceiling": 0.05,
            "newcomer_max_outs": 45,
            "newcomer_max_pitch_mix_opportunities": 200,
        }
        for game in v2["games"].values():
            context = game["priority_context"]
            context["priority_guardrails"] = deepcopy(legacy_policy)
            del context["starter_survival"]
            del context["bullpen_tail_risk"]
        self._set_weak_under_block(v2)

        text = render_confirmed_report(self.packet, self.v1, v2)

        self.assertIn("낮은 불펜 신뢰도와 근소한 언더", text)

    def test_legacy_guardrail_artifact_rejects_current_reason_or_evidence(self):
        legacy = deepcopy(self.v2)
        game = legacy["games"][self.early_game]
        game["priority_context"]["priority_guardrails"] = {
            "minimum_bullpen_confidence": 0.20,
            "weak_under_edge_ceiling": 0.05,
            "newcomer_max_outs": 45,
            "newcomer_max_pitch_mix_opportunities": 200,
        }
        del game["priority_context"]["starter_survival"]
        del game["priority_context"]["bullpen_tail_risk"]

        with_current_reason = deepcopy(legacy)
        with_current_reason["games"][self.early_game]["market_evaluation"][
            "priority_blocks"
        ] = [
            {
                "kind": "side",
                "segment": "full_game",
                "team_id": "NC",
                "reason": "starter_survival_uncertainty_gate",
            }
        ]
        with_current_evidence = deepcopy(legacy)
        with_current_evidence["games"][self.early_game]["priority_context"][
            "starter_survival"
        ] = self._starter_survival_evidence()

        for label, v2 in (
            ("reason", with_current_reason),
            ("evidence", with_current_evidence),
        ):
            with self.subTest(label=label):
                with self.assertRaisesRegex(ValueError, "legacy priority guardrail"):
                    render_confirmed_report(self.packet, self.v1, v2)

    def test_shadow_diagnostics_keep_distinct_side_scopes(self):
        reason = "starter_survival_uncertainty_gate"
        label = "선발 생존 우위가 불확실해 우선순위 제외"
        baseline = render_confirmed_report(self.packet, self.v1, self.v2)
        baseline_priority = baseline.split("## 통합 우선순위", 1)[1].split(
            "## 제한 사항", 1
        )[0]
        v2 = deepcopy(self.v2)
        game = v2["games"][self.early_game]
        evidence = self._starter_survival_evidence()
        evidence["home"]["exit_before_5"] = 0.40
        evidence["away"]["exit_before_5"] = 0.42
        game["priority_context"]["starter_survival"] = evidence
        self._set_market_handicap(game, selected_team="NC")
        market = self._install_producer_market(game)
        self.assertEqual(
            sum(row["reason"] == reason for row in market["priority_blocks"]),
            3,
        )

        text = render_confirmed_report(self.packet, self.v1, v2)
        priority = text.split("## 통합 우선순위", 1)[1].split(
            "## 제한 사항", 1
        )[0]
        limitations = text.split("## 제한 사항", 1)[1]

        self.assertEqual(priority, baseline_priority)
        self.assertEqual(limitations.count(label), 3)
        self.assertIn(f"5이닝 승패 · 팀 SSG: {label}", limitations)
        self.assertIn(f"풀게임 승패 · 팀 NC: {label}", limitations)
        self.assertIn(
            f"풀게임 1.5 핸디캡 · 팀 NC · 기준선 -1.5: {label}",
            limitations,
        )
        self.assertNotIn(reason, text)

    def test_shadow_diagnostics_reject_both_handicap_sides_simultaneously(self):
        reason = "starter_survival_uncertainty_gate"
        v2 = self._v2_with_shadow_block(
            reason,
            {
                "kind": "handicap",
                "segment": "full_game",
                "team_id": "NC",
                "line": -1.5,
            },
            evidence_key="starter_survival",
            evidence=self._starter_survival_evidence(),
        )
        v2["games"][self.early_game]["market_evaluation"]["priority_blocks"].append(
            {
                "kind": "handicap",
                "segment": "full_game",
                "team_id": "SSG",
                "line": 1.5,
                "reason": reason,
            }
        )

        with self.assertRaisesRegex(ValueError, "diagnostic block"):
            render_confirmed_report(self.packet, self.v1, v2)

    def test_report_rejects_invalid_guardrail_policy_and_confidence_values(self):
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
                v2 = deepcopy(self.v2)
                v2["games"][self.early_game]["priority_context"][
                    "priority_guardrails"
                ][field] = value
                with self.assertRaisesRegex(ValueError, "guardrail contract"):
                    render_confirmed_report(self.packet, self.v1, v2)

        for side, value in (
            ("home", True),
            ("home", "0.5"),
            ("home", float("inf")),
            ("away", -0.01),
            ("away", 1.01),
        ):
            with self.subTest(side=side, value=value):
                v2 = deepcopy(self.v2)
                v2["games"][self.early_game]["priority_context"][
                    "bullpen_confidence"
                ][side] = value
                with self.assertRaisesRegex(ValueError, "bullpen confidence"):
                    render_confirmed_report(self.packet, self.v1, v2)

    def test_bullpen_only_labels_consecutive_use_through_previous_day(self):
        packet = deepcopy(self.packet)
        packet["bullpen"]["NC"]["relievers"].append(
            {
                "name": "NC Stale",
                "player_id": "NC-RP3",
                "role_tier": "core",
                "recent_appearances": [
                    {"game_date": "2026-07-20", "pitches": 12, "runs": 0},
                    {"game_date": "2026-07-19", "pitches": 10, "runs": 0},
                ],
            }
        )

        text = render_confirmed_report(packet, self.v1, self.v2)
        bullpen = text.split("## 불펜", 1)[1].split("## 경기 리뷰", 1)[0]
        nc_row = next(
            row for row in bullpen.splitlines() if row.startswith("| NC |")
        )

        self.assertIn("NC Core", nc_row)
        self.assertNotIn("NC Stale", nc_row.split("|")[3])
        self.assertIn("2026-07-24T00:00:00+09:00", nc_row)

    def test_bullpen_deduplicates_doubleheader_appearance_dates(self):
        packet = deepcopy(self.packet)
        packet["bullpen"]["NC"]["relievers"].append(
            {
                "name": "NC Doubleheader",
                "player_id": "NC-RP4",
                "role_tier": "bridge",
                "recent_appearances": [
                    {"game_date": "2026-07-23", "pitches": 9, "runs": 0},
                    {"game_date": "2026-07-23", "pitches": 11, "runs": 0},
                    {"game_date": "2026-07-22", "pitches": 14, "runs": 0},
                ],
            }
        )

        text = render_confirmed_report(packet, self.v1, self.v2)
        bullpen = text.split("## 불펜", 1)[1].split("## 경기 리뷰", 1)[0]
        nc_row = next(
            row for row in bullpen.splitlines() if row.startswith("| NC |")
        )

        self.assertIn("NC Doubleheader", nc_row.split("|")[3])

    def test_bullpen_lists_consecutive_non_core_relievers(self):
        packet = deepcopy(self.packet)
        packet["bullpen"]["NC"]["relievers"].append(
            {
                "name": "NC Middle",
                "player_id": "NC-RP5",
                "role_tier": "middle",
                "recent_appearances": [
                    {"game_date": "2026-07-23", "pitches": 9, "runs": 0},
                    {"game_date": "2026-07-22", "pitches": 14, "runs": 0},
                ],
            }
        )

        text = render_confirmed_report(packet, self.v1, self.v2)
        bullpen = text.split("## 불펜", 1)[1].split("## 경기 리뷰", 1)[0]
        nc_row = next(
            row for row in bullpen.splitlines() if row.startswith("| NC |")
        )

        self.assertNotIn("NC Middle", nc_row.split("|")[2])
        self.assertIn("NC Middle", nc_row.split("|")[3])

    @staticmethod
    def _priority_bytes(rendered):
        return rendered.split("## 통합 우선순위", 1)[1].split(
            "## 제한 사항", 1
        )[0].encode("utf-8")

    @staticmethod
    def _selection_bytes(rendered):
        return rendered.split("## 상품별 통합표", 1)[1].split(
            "## 구종·구속 대응", 1
        )[0].encode("utf-8")

    @staticmethod
    def _v1_side_total_selections(v1):
        return {
            game_id: {
                "side": game["categorical"]["side"],
                "first_five": game["categorical"]["first_five"],
                "totals": deepcopy(game["categorical"]["totals"]),
                "priority": tuple(
                    (row["product"], row["selection"])
                    for row in game["categorical"]["priority_scores"]
                    if row["product"]
                    in {
                        "full_game_side",
                        "first_five_side",
                        "full_game_total",
                        "first_five_total",
                    }
                ),
            }
            for game_id, game in v1.items()
        }

    @staticmethod
    def _comparison_conflict_pair():
        return [
            {
                "product": "full_game_side",
                "reason": "side_handicap_family_conflict",
            },
            {
                "product": "full_game_handicap",
                "reason": "side_handicap_family_conflict",
            },
        ]

    @staticmethod
    def _weak_under_block():
        return {
            "kind": "total",
            "segment": "full_game",
            "direction": "under",
            "line": 8.5,
            "reason": "weak_under_low_bullpen_confidence",
        }

    @staticmethod
    def _side_priority_block(reason):
        return {
            "kind": "side",
            "team_id": "NC",
            "reason": reason,
        }

    @staticmethod
    def _newcomer_side_block():
        return {
            "kind": "side",
            "segment": "full_game",
            "team_id": "NC",
            "reason": "newcomer_starter_sample_gate",
        }

    @staticmethod
    def _newcomer_total_block():
        return {
            "kind": "total",
            "segment": "full_game",
            "direction": "under",
            "line": 8.5,
            "reason": "newcomer_starter_sample_gate",
        }

    @staticmethod
    def _market_handicap(*, selected_team):
        if selected_team == "NC":
            cover, no_cover = 0.56, 0.44
            displayed_team, displayed_line = "NC", -1.5
        else:
            cover, no_cover = 0.44, 0.56
            displayed_team, displayed_line = "SSG", 1.5
        return {
            "available": True,
            "team_id": "NC",
            "line": -1.5,
            "probabilities": {"cover": cover, "no_cover": no_cover},
            "segment": "full_game",
            "displayed_selection": {
                "team_id": displayed_team,
                "line": displayed_line,
                "selection_probability": max(cover, no_cover),
            },
        }

    @staticmethod
    def _forged_comparison_handicap():
        return {
            "available": True,
            "selection": "SSG +1.5",
            "selection_probability": 0.56,
            "probability_basis": "표시 핸디캡 적중확률",
            "team_id": "SSG",
            "line": 1.5,
            "raw_team_id": "NC",
            "raw_line": -1.5,
            "raw_cover_probability": 0.44,
            "limitations": [],
        }

    def _bind_comparison_side_to_market(self, v1, game):
        expected = compare_v1_v2(v1[self.early_game], game)
        game["comparison"]["products"]["full_game_side"] = deepcopy(
            expected["products"]["full_game_side"]
        )

    def _set_market_bound_comparison_conflict(self, v1, v2):
        game = v2["games"][self.early_game]
        self._use_legacy_guardrail_context(game)
        self._set_market_handicap(game, selected_team="SSG")
        self._bind_comparison_conflict_from_producer(v1, game)

    def _set_market_handicap(self, game, *, selected_team):
        market = game["market_evaluation"]
        game["baseball_projection"]["margin_summary"] = {
            "mean": -3.0 if selected_team == "NC" else 0.0,
            "stddev": 3.0,
        }
        market["threshold_snapshot"]["full_game_handicap"] = {
            "team_id": "NC",
            "line": -1.5,
        }
        translated = market_module.translate_thresholds(
            game["baseball_projection"],
            market["threshold_snapshot"],
            priority_context=game["priority_context"],
        )
        market["products"]["full_game_handicap"] = deepcopy(
            translated["products"]["full_game_handicap"]
        )
        market["unavailable_products"].pop("full_game_handicap", None)

    def _bind_comparison_conflict_from_producer(self, v1, game):
        expected = compare_v1_v2(v1[self.early_game], game)
        self.assertEqual(
            expected["integrated_priority_blocks"],
            self._comparison_conflict_pair(),
        )
        game["comparison"]["products"]["full_game_side"] = deepcopy(
            expected["products"]["full_game_side"]
        )
        game["comparison"]["products"]["full_game_handicap"] = deepcopy(
            expected["products"]["full_game_handicap"]
        )
        game["comparison"]["agreements"] = deepcopy(expected["agreements"])
        game["comparison"]["integrated_priority_blocks"] = deepcopy(
            expected["integrated_priority_blocks"]
        )

    def _set_weak_under_block(self, v2):
        game = v2["games"][self.early_game]
        self._use_legacy_guardrail_context(game)
        game["priority_context"]["bullpen_confidence"]["away"] = 0.19
        game["market_evaluation"]["priority_blocks"] = [
            self._weak_under_block()
        ]

    def _set_newcomer_context(self, v2):
        game = v2["games"][self.early_game]
        self._use_legacy_guardrail_context(game)
        game["priority_context"]["starter_sample"] = {
            "away": {
                "outs": 24,
                "pitch_mix_opportunities": 80,
                "exit_opportunities": 1,
                "exit_history_available": True,
            },
            "home": {
                "outs": 90,
                "pitch_mix_opportunities": 320,
                "exit_opportunities": 5,
                "exit_history_available": True,
            },
        }

    @staticmethod
    def _run_conversion_evidence(*, traffic_lift):
        components = {
            name: {
                "value": traffic_lift if name == "traffic_lift" else 0.0,
                "opportunities": 60,
                "prior": 0.0,
                "observed": True,
                "eligible": True,
            }
            for name in (
                "traffic_lift",
                "damage_lift",
                "conversion_lift",
                "top_six_extra_base_hit_density",
                "ground_ball_double_play_exposure",
            )
        }
        components["ground_ball_double_play_exposure"]["prior"] = 0.0445
        components["runner_advancement"] = {
            "value": None,
            "opportunities": 0,
            "prior": 0.0,
            "observed": False,
            "eligible": False,
        }
        components["top_six_adjacency"] = {
            "connected_pairs": 5,
            "lineup_break_count": 0,
            "opportunities": 5,
            "prior": 0.0,
            "observed": True,
            "eligible": True,
        }
        return {
            "components": components,
            "coverage": {
                "visual_players": 7,
                "lineup_size": 9,
                "effective_plate_appearances": 360,
            },
        }

    @staticmethod
    def _use_legacy_guardrail_context(game):
        policy = game["priority_context"]["priority_guardrails"]
        game["priority_context"]["priority_guardrails"] = {
            key: policy[key]
            for key in (
                "minimum_bullpen_confidence",
                "weak_under_edge_ceiling",
                "newcomer_max_outs",
                "newcomer_max_pitch_mix_opportunities",
            )
        }
        game["priority_context"].pop("starter_survival", None)
        game["priority_context"].pop("bullpen_tail_risk", None)

    def _set_newcomer_side_block(self, v2):
        self._set_newcomer_context(v2)
        v2["games"][self.early_game]["market_evaluation"][
            "priority_blocks"
        ] = [self._newcomer_side_block(), self._newcomer_total_block()]

    def _v2_with_shadow_block(
        self,
        reason,
        block,
        *,
        evidence_key,
        evidence,
        duplicate=False,
    ):
        v2 = deepcopy(self.v2)
        game = v2["games"][self.early_game]
        guarded = {**block, "reason": reason}
        game["market_evaluation"]["priority_blocks"] = [guarded]
        if duplicate:
            game["market_evaluation"]["priority_blocks"].append(
                deepcopy(guarded)
            )
        self._bind_shadow_products(game, game["market_evaluation"]["priority_blocks"])
        if evidence is not None:
            game["priority_context"][evidence_key] = deepcopy(evidence)
        else:
            game["priority_context"].pop(evidence_key, None)
        return v2

    def _install_producer_market(self, game):
        thresholds = deepcopy(
            game["market_evaluation"]["threshold_snapshot"]
        )
        market = market_module.translate_thresholds(
            game["baseball_projection"],
            thresholds,
            priority_context=game["priority_context"],
        )
        snapshot = market_module.normalize_thresholds(thresholds)
        market["threshold_snapshot"] = thresholds
        market["provenance"] = dict(snapshot.provenance)
        game["market_evaluation"] = market
        self._bind_shadow_products(game, market["priority_blocks"])
        return market

    @staticmethod
    def _bind_shadow_products(game, blocks):
        products = game["comparison"]["products"]
        for block in blocks:
            reason = block["reason"]
            product_name = {
                ("side", "full_game"): "full_game_side",
                ("side", "first_five"): "first_five_side",
                ("handicap", "full_game"): "full_game_handicap",
                ("total", "full_game"): "full_game_total",
            }.get((block.get("kind"), block.get("segment")))
            if product_name is None:
                continue
            if block["kind"] == "side":
                if "team_id" not in block:
                    continue
                product = products.setdefault(
                    product_name,
                    {
                        "available": True,
                        "selection": (
                            f"{block['team_id']} 5이닝 승"
                            if block["segment"] == "first_five"
                            else f"{block['team_id']} 승"
                        ),
                        "team_id": block["team_id"],
                        "limitations": [],
                    },
                )
            elif block["kind"] == "handicap":
                if "team_id" not in block or "line" not in block:
                    continue
                product = products.setdefault(
                    product_name,
                    {
                        "available": True,
                        "selection": f"{block['team_id']} {block['line']:+g}",
                        "team_id": block["team_id"],
                        "line": block["line"],
                        "limitations": [],
                    },
                )
            else:
                product = products[product_name]
            product.setdefault("limitations", []).append(reason)

    @staticmethod
    def _starter_survival_evidence():
        return {
            "away": {
                "expected_outs": 14.8,
                "exit_before_5": 0.42,
                "uncertainty": 0.61,
            },
            "home": {
                "expected_outs": 16.2,
                "exit_before_5": 0.24,
                "uncertainty": 0.38,
            },
        }

    @staticmethod
    def _bullpen_tail_risk_evidence():
        return {
            "away": {
                "risk": 0.4,
                "variance_weight": 0.45,
                "effective_sigma": 0.18,
            },
            "home": {
                "risk": 0.2,
                "variance_weight": 0.45,
                "effective_sigma": 0.09,
            },
        }

    @staticmethod
    def _lineup(game_id, *, away, home, first_pitch):
        return {
            "game_id": game_id,
            "away_team_id": away,
            "home_team_id": home,
            "scheduled_first_pitch": first_pitch,
            "away_starter": {
                "player_id": f"{away}-SP",
                "name": f"{away} Starter",
                "hand": "R",
            },
            "home_starter": {
                "player_id": f"{home}-SP",
                "name": f"{home} Starter",
                "hand": "L",
            },
            "away_lineup": [
                {
                    "player_id": f"{away}-H{slot}",
                    "name": f"{away} Hitter {slot}",
                    "slot": slot,
                }
                for slot in range(1, 10)
            ],
            "home_lineup": [
                {
                    "player_id": f"{home}-H{slot}",
                    "name": f"{home} Hitter {slot}",
                    "slot": slot,
                }
                for slot in range(1, 10)
            ],
        }

    @staticmethod
    def _v1(game_id, away, home, *, priorities):
        return {
            "schema_version": "v1-pregame-capture.v1",
            "game_id": game_id,
            "away_team_id": away,
            "home_team_id": home,
            "scheduled_first_pitch": "2026-07-24T18:30:00+09:00",
            "categorical": {
                "side": away,
                "run_line": {"team_id": away, "line": -1.5},
                "first_five": away,
                "totals": {"full_game": "under", "first_five": "over"},
                "explicit_score": [6, 3],
                "priority_scores": priorities,
            },
            "narrative": {"text": "구조화 판단과 분리된 설명"},
        }

    @staticmethod
    def _v2_game(game_id, away, home, side_probability):
        return {
            "schema_version": "v2-live-game.v1",
            "game_id": game_id,
            "status": "projected",
            "market_status": "available",
            "priority_context": {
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
                "starter_survival": ConfirmedReportTest._starter_survival_evidence(),
                "bullpen_tail_risk": ConfirmedReportTest._bullpen_tail_risk_evidence(),
                "bullpen_confidence": {"home": 0.72, "away": 0.68},
            },
            "market_evaluation": {
                "status": "available",
                "provenance": {"side_team_id": away},
                "threshold_snapshot": {
                    "side": {"team_id": away},
                    "full_game_total": 8.5,
                },
                "products": {
                    "full_game_side": {
                        "available": True,
                        "home_team": home,
                        "away_team": away,
                        "probabilities": {
                            "home": 0.30,
                            "away": 0.60,
                            "tie": 0.10,
                        },
                        "conditional_probabilities": {
                            "home": 0.333333,
                            "away": 0.666667,
                        },
                        "segment": "full_game",
                    },
                    "full_game_total": {
                        "available": True,
                        "line": 8.5,
                        "probabilities": {
                            "under": 0.53,
                            "over": 0.47,
                            "push": 0.0,
                        },
                    },
                },
                "priorities": [],
                "priority_blocks": [],
                "unavailable_products": {
                    "full_game_handicap": (
                        "full_game_handicap_threshold_missing"
                    ),
                    "first_five_handicap": (
                        "first_five_handicap_threshold_missing"
                    ),
                    "first_five_total": "first_five_total_threshold_missing",
                },
                "data_quality": [],
            },
            "comparison": {
                "products": {
                    "full_game_side": {
                        "available": True,
                        "selection": f"{away} 승",
                        "team_id": away,
                        "selection_probability": side_probability,
                        "probability_basis": "무승부 제외 표시 선택지 적중확률",
                        "limitations": [],
                    },
                    "full_game_total": {
                        "available": True,
                        "selection": "8.5 언더",
                        "line": 8.5,
                        "selection_probability": 0.57891,
                        "probability_basis": "표시 선택지 적중확률",
                        "limitations": [],
                    },
                },
                "agreements": {
                    "full_game_side": "agree",
                    "full_game_total": "agree",
                },
            },
            "baseball_projection": {
                "winner_summary": {
                    "home_win_probability": 0.30,
                    "away_win_probability": 0.60,
                    "tie_probability": 0.10,
                },
                "score_summary": {
                    "full_game_total": {
                        "mean": 8.42473013790017,
                        "stddev": 1.0,
                    }
                },
                "full_game": {
                    "away_team": away,
                    "home_team": home,
                    "away_win_probability": 0.60,
                    "home_win_probability": 0.30,
                    "tie_probability": 0.10,
                    "away": {"mean": 5.7},
                    "home": {"mean": 3.2},
                },
                "first_five": {
                    "away_team": away,
                    "home_team": home,
                    "away_win_probability": 0.40,
                    "home_win_probability": 0.55,
                    "tie_probability": 0.05,
                    "away": {"mean": 2.4},
                    "home": {"mean": 2.7},
                },
            },
            "quality": {"flags": []},
            "data_quality": {
                "classification": "source-backed",
                "limitations": [],
            },
        }

    @staticmethod
    def _cycle_window(traffic, damage, plate_appearances):
        return {
            "traffic": {
                "rate": traffic,
                "opportunities": plate_appearances,
            },
            "damage": {
                "rate": damage,
                "opportunities": plate_appearances,
            },
        }

    @classmethod
    def _operational_cycle(cls, team):
        return {
            "team_id": team,
            "overall": {
                "season": cls._cycle_window(0.358, 0.411, 3431),
                "windows": {
                    "30day": cls._cycle_window(0.346, 0.421, 718),
                    "7day": cls._cycle_window(0.317, 0.402, 200),
                    "3day": cls._cycle_window(0.395, 0.450, 43),
                },
            },
            "opposing_hand": {
                "season": cls._cycle_window(0.349, 0.396, 2666),
                "windows": {
                    "30day": cls._cycle_window(0.339, 0.397, 603),
                    "7day": cls._cycle_window(0.323, 0.380, 131),
                },
            },
            "source_as_of": "2026-07-22 final",
        }

    @classmethod
    def _short_window_cycle(
        cls,
        team,
        *,
        confirm_30day=True,
        confirm_opponent=True,
    ):
        return {
            "team_id": team,
            "overall": {
                "season": cls._cycle_window(0.350, 0.420, 900),
                "windows": {
                    "30day": cls._cycle_window(
                        0.320 if confirm_30day else 0.370,
                        0.390 if confirm_30day else 0.450,
                        120,
                    ),
                    "7day": cls._cycle_window(0.290, 0.350, 48),
                    "3day": cls._cycle_window(0.270, 0.330, 24),
                },
            },
            "opposing_hand": {
                "season": cls._cycle_window(0.340, 0.410, 420),
                "windows": {
                    "30day": cls._cycle_window(
                        0.300 if confirm_opponent else 0.360,
                        0.370 if confirm_opponent else 0.430,
                        38,
                    ),
                },
            },
            "source_as_of": "2026-07-22 final",
        }

    @staticmethod
    def _short_window_routes(packet, *, floor=20):
        return report_module.short_window_signals_by_game(
            tuple(packet["confirmed_lineups"].items()),
            packet["batting_cycles"],
            minimum_plate_appearances=floor,
        )


if __name__ == "__main__":
    unittest.main()
