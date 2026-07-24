from __future__ import annotations

from copy import deepcopy
import unittest

from analysis_tools.pregame_operations.report import render_confirmed_report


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
                        {"pitch_type": "포심", "usage": 0.55, "velocity_kph": 149.2},
                        {"pitch_type": "포크", "usage": 0.30, "velocity_kph": 137.4},
                    ]
                },
                "NC-SP": {
                    "full_pitch_mix": [
                        {"pitch_type": "슬라이더", "usage": 0.47, "velocity_kph": 139.1}
                    ]
                },
            },
            "batting_cycles": {
                team: {
                    "team_id": team,
                    "traffic_rate": 0.331,
                    "traffic_change": 0.012,
                    "damage_rate": 0.421,
                    "damage_change": -0.008,
                    "plate_appearances": 74,
                    "as_of": "2026-07-23T23:00:00+09:00",
                }
                for team in ("NC", "SSG", "KT", "LG")
            },
            "bullpen": {
                "NC": {
                    "team_id": "NC",
                    "as_of": "2026-07-23T23:00:00+09:00",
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
                "month": self._cycle_window(0.390, 0.470, 120),
                "week": self._cycle_window(0.420, 0.520, 45),
                "3_day": self._cycle_window(0.460, 0.580, 12),
            },
            "opposing_hand": {
                "season": self._cycle_window(0.350, 0.410, 90),
                "30_day": self._cycle_window(0.430, 0.540, 38),
                "7_day": self._cycle_window(0.470, 0.610, 22),
            },
            "as_of": "2026-07-23T23:00:00+09:00",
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
            "| SSG · 통합 | 0.319/0.429 | 미확보 | 미확보 | "
            "미확보 | 0.331/0.421 |",
            cycle,
        )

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
            "comparison": {
                "products": {
                    "full_game_side": {
                        "available": True,
                        "selection": f"{away} 승",
                        "selection_probability": side_probability,
                        "probability_basis": "무승부 제외 표시 선택지 적중확률",
                        "limitations": [],
                    },
                    "full_game_total": {
                        "available": True,
                        "selection": "8.5 언더",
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
                "full_game": {
                    "away_team": away,
                    "home_team": home,
                    "away": {"mean": 5.7},
                    "home": {"mean": 3.2},
                }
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
            "traffic_rate": traffic,
            "damage_rate": damage,
            "plate_appearances": plate_appearances,
        }


if __name__ == "__main__":
    unittest.main()
