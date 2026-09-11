from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from io import StringIO
from unittest.mock import ANY, patch

import analysis_tools.model_v2.cli as cli_module
from analysis_tools.model_v2.cli import EXIT_SOURCE_ERROR, main
from analysis_tools.model_v2.calibration_data import FirstFiveTrainingRow
from analysis_tools.model_v2.comparison import compare_v1_v2
from analysis_tools.model_v2.guardrail_labels import (
    SHADOW_GUARDRAIL_REASON_LABELS,
)
from analysis_tools.model_v2.live_input import LiveInputError
from analysis_tools.model_v2.first_five_calibration import (
    FirstFiveCalibrationFitError,
    FirstFiveCalibrationRevisionError,
    calibration_builder_revision as first_five_calibration_builder_revision,
)
from analysis_tools.model_v2.handoff_residual import (
    CALIBRATION_BUILDER_FILES as HANDOFF_CALIBRATION_BUILDER_FILES,
)
from analysis_tools.model_v2.live_pipeline import project_live_slate
from analysis_tools.model_v2.live_report import (
    PinnedReportRoot,
    _open_directory,
    _open_existing_child_directory,
    _write_immutable_text_at,
    render_live_game_report,
    render_live_slate_report,
    write_live_reports,
)
from analysis_tools.model_v2.live_sources import LiveSourceError
from analysis_tools.model_v2.reference_stats import ReferenceStatsError
from analysis_tools.model_v2.run_conversion_support import (
    RunConversionSupportFitError,
)
from tests.model_v2.test_live_pipeline import _SlateFixture
from tools.model_v2 import COMMANDS


HEADINGS = (
    "구종·구속 대응",
    "경기별 리뷰",
    "V1·V2 비교",
    "상품별 독립 분석",
    "최종 V1 우선순위",
    "V2 진단 우선순위",
)

LIVE_SLATE_FIXTURE = (
    Path(__file__).resolve().parents[1]
    / "fixtures"
    / "model_v2"
    / "live_slate"
)
REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
REVISION = subprocess.run(
    ["git", "rev-parse", "HEAD"],
    cwd=REPOSITORY_ROOT,
    text=True,
    capture_output=True,
    check=True,
).stdout.strip()
FIRST_FIVE_REVISION = first_five_calibration_builder_revision(require_clean=False)
HISTORICAL_FIRST_FIVE_REVISION = subprocess.run(
    ["git", "rev-parse", f"{FIRST_FIVE_REVISION}^"],
    cwd=REPOSITORY_ROOT,
    text=True,
    capture_output=True,
    check=True,
).stdout.strip()
LIVE_SLATE_GAME_IDS = {
    "20260719-KIA-SSG",
    "20260719-KT-LG",
    "20260719-LT-SS",
    "20260719-OB-NC",
    "20260719-WO-HH",
}
SYNTHETIC_MINIMUM_PROFILE = "synthetic-minimum-v1"
SYNTHETIC_MINIMUM_REPORT = "synthetic&#45;minimum&#45;v1"
ORIGINAL_SOURCE_HASHES = {
    "final_snapshot": (
        "sha256:dc27c0f99a077b8089a5af42d112e716"
        "ff4127c23d619d205e5fd8f18f69e85a"
    ),
    "visual_response": (
        "sha256:68e0e9cd3c998304712d7fc3e7f275ad"
        "12065a4743ea143a8a07ea230a8ca5b8"
    ),
}


def _partial_causal_first_five_rows():
    kst = timezone(timedelta(hours=9))
    start = date(2024, 3, 1)
    delayed_until = datetime(2024, 4, 15, 12, tzinfo=kst)
    rows = []
    for index in range(100):
        game_date = start + timedelta(days=index)
        first_pitch = datetime.combine(
            game_date, datetime.min.time(), kst
        ) + timedelta(hours=18)
        source = "sha256:" + hashlib.sha256(
            f"partial-fold-{index}".encode("utf-8")
        ).hexdigest()
        rows.append(
            FirstFiveTrainingRow(
                "first-five-training-row.v1",
                f"{game_date:%Y%m%d}-AA-BB-G1",
                game_date,
                first_pitch,
                (source,),
                first_pitch - timedelta(hours=2),
                delayed_until if index < 40 else first_pitch + timedelta(hours=4),
                (),
                "AA",
                5,
                10,
                "A",
                "5",
            )
        )
    return tuple(rows)


def _write_mock_calibration_pointer(path: Path) -> bytes:
    data = (
        json.dumps(
            {
                "generation_id": "g-" + "1" * 64,
                "manifest_hash": "sha256:" + "2" * 64,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n"
    ).encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    path.chmod(0o600)
    return data
ACTUAL_PROFILE_GAP_FIXTURE = LIVE_SLATE_FIXTURE / "actual_profile_gap"
ACTUAL_PROFILE_GAP_REASON = (
    "source_id=actual-baseball-evidence; lane=baseball_evidence; "
    "hitter profile coverage 0/9 is below 7"
)


def _rehash_slate(slate):
    payload = dict(slate)
    payload.pop("slate_hash", None)
    payload.pop("slate_path", None)
    encoded = (
        json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
        + "\n"
    ).encode("utf-8")
    slate["slate_hash"] = "sha256:" + hashlib.sha256(encoded).hexdigest()


def _game_artifact():
    return {
        "schema_version": "v2-live-game.v1",
        "game_id": "20260721-AWAY-HOME-01",
        "game_date": "2026-07-21",
        "status": "projected",
        "market_status": "available",
        "data_quality": {
            "classification": "source-backed",
            "limitations": [],
        },
        "baseball_projection": {
            "full_game": {
                "away_team": "AWAY",
                "home_team": "HOME",
                "away": {"mean": 4.2},
                "home": {"mean": 4.8},
                "away_win_probability": 0.35,
                "home_win_probability": 0.40,
                "tie_probability": 0.25,
            },
            "starter_sources": {
                "away": {"starter_id": "AWAY-SP"},
                "home": {"starter_id": "HOME-SP"},
            },
        },
        "response_detail": {
            "away": {
                "lineup": [
                    {"slot": 1, "player_id": "A1", "name": "원정 1번"},
                    {"slot": 2, "player_id": "A2", "name": "원정 2번"},
                ],
                "pitch_velocity": {
                    "full_lineup": {"pitch_avg": 0.281, "velocity_avg": 0.274},
                    "top_six": {"pitch_avg": 0.292, "velocity_avg": 0.286},
                    "good_hitters": [
                        {
                            "player_id": "A1",
                            "slot": 1,
                            "pitch_avg": 0.321,
                            "velocity_avg": 0.307,
                        }
                    ],
                },
            },
            "home": {
                "lineup": [
                    {"slot": 1, "player_id": "H1", "name": "홈 1번"},
                ],
                "pitch_velocity": {
                    "full_lineup": {"pitch_avg": 0.267, "velocity_avg": 0.263},
                    "top_six": {"pitch_avg": 0.275, "velocity_avg": 0.271},
                    "good_hitters": [
                        {
                            "player_id": "H1",
                            "slot": 1,
                            "pitch_avg": 0.300,
                            "velocity_avg": 0.295,
                        }
                    ],
                },
            },
        },
        "quality": {"flags": ["context:missing_weather"]},
        "comparison": {
            "authority": {
                "production": "V1",
                "diagnostic": "V2",
                "v2_replaces_v1": False,
            },
            "products": {
                "full_game_side": {
                    "available": True,
                    "selection": "HOME 승",
                    "selection_probability": 0.60,
                    "raw_probabilities": {
                        "home": 0.40,
                        "away": 0.35,
                        "tie": 0.25,
                    },
                    "limitations": [],
                },
                "full_game_total": {
                    "available": False,
                    "selection": None,
                    "selection_probability": None,
                    "limitations": ["full_game_total_threshold_missing"],
                },
            },
            "agreements": {
                "full_game_side": "agree",
                "full_game_total": "unavailable",
            },
            "v1_final_priority": [
                {"product": "full_game_side", "selection": "HOME 승"}
            ],
            "v2_diagnostic_priority": [
                {
                    "product": "full_game_side",
                    "selection": "HOME 승",
                    "selection_probability": 0.60,
                }
            ],
        },
    }


def _source_backed_artifact_with_blocks(priority_blocks):
    projection = {
        "baseball_projection": {
            "full_game": {
                "home_team": "HOME",
                "away_team": "AWAY",
                "home_win_probability": 0.6,
                "away_win_probability": 0.3,
                "tie_probability": 0.1,
                "home": {"mean": 4.8},
                "away": {"mean": 4.2},
            },
            "first_five": {
                "home_team": "HOME",
                "away_team": "AWAY",
                "home_win_probability": 0.55,
                "away_win_probability": 0.35,
                "tie_probability": 0.1,
                "home": {"mean": 2.7},
                "away": {"mean": 2.1},
            },
            "winner_summary": {
                "home_team": "HOME",
                "away_team": "AWAY",
                "home_win_probability": 0.6,
                "away_win_probability": 0.3,
                "tie_probability": 0.1,
            },
            "score_summary": {
                "home": {"mean": 4.8},
                "away": {"mean": 4.2},
            },
        },
        "market_evaluation": {
            "status": "available",
            "products": {
                "full_game_side": {
                    "available": True,
                    "home_team": "HOME",
                    "away_team": "AWAY",
                    "probabilities": {
                        "home": 0.6,
                        "away": 0.3,
                        "tie": 0.1,
                    },
                },
                "full_game_total": {
                    "available": True,
                    "line": 8.5,
                    "probabilities": {
                        "under": 0.56,
                        "over": 0.44,
                        "push": 0.0,
                    },
                },
            },
            "priority_blocks": deepcopy(priority_blocks),
            "priorities": [],
        },
    }
    artifact = _game_artifact()
    artifact["baseball_projection"] = deepcopy(projection["baseball_projection"])
    artifact["market_evaluation"] = deepcopy(projection["market_evaluation"])
    artifact["comparison"] = compare_v1_v2(
        {
            "categorical": {
                "side": "HOME",
                "first_five": "HOME",
                "totals": {"full_game": "under", "first_five": "over"},
            }
        },
        projection,
    )
    return artifact


class LiveReportTest(unittest.TestCase):
    def test_game_report_has_required_korean_sections_and_tables(self):
        report = render_live_game_report(_game_artifact())

        for heading in HEADINGS:
            self.assertIn(f"## {heading}", report)
        self.assertIn(
            "경기 | 상대 선발(투구 손·주요 구종) | 전체 구종/구속 AVG | "
            "1-6번 구종/구속 AVG | 대응 좋은 타자 | 데이터 품질",
            report,
        )
        self.assertIn(
            "상품 | V1 운영 판단 | V2 표시 선택지 | V2 선택지 적중확률 | "
            "일치 여부 | 제한 사유",
            report,
        )
        self.assertIn("HOME 승 | 60.0%", report)
        self.assertIn("보조 원시 확률", report)
        self.assertIn("홈 40.0%", report)
        self.assertIn("원정 35.0%", report)
        self.assertIn("무승부 25.0%", report)
        self.assertIn("원정 1번 (.321/.307)", report)
        self.assertIn("최종 운영 권한은 V1", report)

    def test_blocked_game_excludes_all_stale_analysis_fields(self):
        artifact = _game_artifact()
        artifact.update(
            {
                "status": "blocked",
                "market_status": "not_evaluated",
                "error": {
                    "type": "BlockedInput",
                    "message": "blocked artifact truth",
                },
                "shadow": {"reason": "game_blocked"},
            }
        )
        comparison = artifact["comparison"]
        comparison["products"]["full_game_side"][
            "selection"
        ] = "STALEPRODUCTPICK"
        comparison["v1_final_priority"][0]["selection"] = "STALEV1PICK"
        comparison["v2_diagnostic_priority"][0][
            "selection"
        ] = "STALEV2PICK"

        report = render_live_game_report(artifact)

        self.assertIn("분석 차단", report)
        for stale_value in (
            "STALEPRODUCTPICK",
            "STALEV1PICK",
            "STALEV2PICK",
            "최종 운영 권한은 V1",
        ):
            with self.subTest(stale_value=stale_value):
                self.assertNotIn(stale_value, report)

    def test_blocked_game_does_not_show_projected_missing_comparison_note(self):
        artifact = _game_artifact()
        artifact.update(
            {
                "status": "blocked",
                "market_status": "not_evaluated",
                "error": {"type": "BlockedInput", "message": "blocked"},
                "shadow": {"reason": "game_blocked"},
            }
        )
        artifact.pop("comparison")

        report = render_live_game_report(artifact)

        self.assertIn("분석 차단", report)
        self.assertNotIn("비교 자료가 없어", report)

    def test_slate_report_uses_game_id_mapping_and_separate_priorities(self):
        first = _game_artifact()
        second = _game_artifact()
        second["game_id"] = "20260721-OTHER-SECOND-01"
        second["baseball_projection"]["full_game"]["away_team"] = "OTHER"
        second["baseball_projection"]["full_game"]["home_team"] = "SECOND"
        slate = {
            "schema_version": "v2-live-slate.v1",
            "game_date": "2026-07-21",
            "mode": "replay",
            "counts": {"projected": 2, "blocked": 0, "market_partial": 0},
            "games": {
                second["game_id"]: second,
                first["game_id"]: first,
            },
            "shadow": {
                "eligible": False,
                "enrolled": False,
                "reason": "retrospective_replay",
            },
        }

        report = render_live_slate_report(slate)

        for heading in HEADINGS:
            self.assertEqual(report.count(f"## {heading}"), 1)
        self.assertLess(report.index(first["game_id"]), report.index(second["game_id"]))
        self.assertIn("### V1 경기별 우선순위", report)
        self.assertIn("### V2 확률순 진단 우선순위", report)

    def test_shadow_guardrails_render_korean_in_game_and_slate_reports(self):
        cases = (
            (
                "starter_survival_uncertainty_gate",
                "선발 생존 우위가 불확실해 우선순위 제외",
                {
                    "kind": "side",
                    "segment": "first_five",
                    "team_id": "HOME",
                },
                "first_five_side",
            ),
            (
                "weak_under_late_bullpen_tail_risk",
                "후반 불펜 꼬리 위험과 근소한 언더가 겹쳐 우선순위 제외",
                {
                    "kind": "total",
                    "segment": "full_game",
                    "direction": "under",
                    "line": 8.5,
                },
                "full_game_total",
            ),
            (
                "run_conversion_support_artifact_unavailable",
                "득점 전환 교정 근거가 없어 우선순위 제외",
                {
                    "kind": "side",
                    "segment": "full_game",
                    "team_id": "HOME",
                },
                "full_game_side",
            ),
        )
        unknown = "unknown_reason ![원격](https://remote.invalid/pixel.png)"

        for reason, label, block, product in cases:
            with self.subTest(reason=reason):
                baseline_artifact = _source_backed_artifact_with_blocks([])
                baseline_game = render_live_game_report(baseline_artifact)
                baseline_slate = render_live_slate_report(
                    self._slate_for(baseline_artifact)
                )
                guarded = {**block, "reason": reason}
                artifact = _source_backed_artifact_with_blocks(
                    [
                        guarded,
                        deepcopy(guarded),
                        {**block, "reason": unknown},
                    ]
                )

                self.assertEqual(
                    artifact["data_quality"]["classification"], "source-backed"
                )
                self.assertEqual(
                    artifact["comparison"]["products"][product]["limitations"],
                    [reason, unknown],
                )
                self.assertEqual(
                    [
                        row["reason"]
                        for row in artifact["market_evaluation"][
                            "priority_blocks"
                        ]
                    ],
                    [reason, reason, unknown],
                )

                game_report = render_live_game_report(artifact)
                slate_report = render_live_slate_report(self._slate_for(artifact))

                for report in (game_report, slate_report):
                    self.assertEqual(report.count(label), 1)
                    self.assertNotIn(reason, report)
                    self.assertIn("unknown&#95;reason", report)
                    self.assertNotIn("![원격]", report)
                    self.assertNotIn("https://remote.invalid", report)
                self.assertEqual(
                    self._v1_priority_section(game_report),
                    self._v1_priority_section(baseline_game),
                )
                self.assertEqual(
                    self._v1_priority_section(slate_report),
                    self._v1_priority_section(baseline_slate),
                )

    def test_shadow_guardrail_label_registry_is_immutable(self):
        self.assertEqual(
            SHADOW_GUARDRAIL_REASON_LABELS,
            {
                "starter_survival_uncertainty_gate": (
                    "선발 생존 우위가 불확실해 우선순위 제외"
                ),
                "weak_under_late_bullpen_tail_risk": (
                    "후반 불펜 꼬리 위험과 근소한 언더가 겹쳐 우선순위 제외"
                ),
                "first_five_total_calibration_pending": (
                    "5이닝 득점 교정 검증 중이라 통합 우선순위 제외"
                ),
                "run_conversion_support_artifact_unavailable": (
                    "득점 전환 교정 근거가 없어 우선순위 제외"
                ),
            },
        )
        with self.assertRaises(TypeError):
            SHADOW_GUARDRAIL_REASON_LABELS[
                "starter_survival_uncertainty_gate"
            ] = "drift"

    def test_report_escapes_markdown_table_values(self):
        artifact = _game_artifact()
        artifact["response_detail"]["away"]["lineup"][0]["name"] = (
            'A\\|B\n<img src="x" onerror="alert(1)">& 타자'
        )

        report = render_live_game_report(artifact)

        self.assertIn(
            r"A\\\|B &lt;img src=&quot;x&quot; "
            r"onerror=&quot;alert(1)&quot;&gt;&amp; 타자",
            report,
        )
        self.assertNotIn("<img", report)
        self.assertNotIn("B\n", report)

    @staticmethod
    def _slate_for(artifact):
        return {
            "schema_version": "v2-live-slate.v1",
            "game_date": "2026-07-21",
            "mode": "replay",
            "counts": {"projected": 1, "blocked": 0, "market_partial": 0},
            "games": {artifact["game_id"]: artifact},
        }

    @staticmethod
    def _v1_priority_section(report):
        return report.split("## 최종 V1 우선순위", 1)[1].split(
            "## V2 진단 우선순위", 1
        )[0]

    def test_report_neutralizes_active_gfm_constructs_in_table_cells(self):
        artifact = _game_artifact()
        artifact["response_detail"]["away"]["lineup"][0]["name"] = (
            "외부입력 ![이미지](https://remote.invalid/pixel.png) "
            "[링크](https://remote.invalid/) **강조** _밑줄_ `코드` "
            "#제목 -목록 +항목 ~~취소~~ [괄호](값) "
            "www.remote.invalid mail@remote.invalid"
        )

        report = render_live_game_report(artifact)
        table_row = next(
            line for line in report.splitlines() if "외부입력" in line
        )

        for active_gfm in (
            "![이미지]",
            "[링크](",
            "**강조**",
            "_밑줄_",
            "`코드`",
            "#제목",
            "-목록",
            "+항목",
            "~~취소~~",
            "[괄호](값)",
            "https://remote.invalid",
            "www.remote.invalid",
            "mail@remote.invalid",
        ):
            with self.subTest(active_gfm=active_gfm):
                self.assertNotIn(active_gfm, table_row)
        self.assertIn(
            "외부입력 &#33;&#91;이미지&#93;&#40;"
            "https&#58;//remote.invalid/pixel.png&#41;",
            table_row,
        )
        self.assertIn("&#42;&#42;강조&#42;&#42;", table_row)
        self.assertIn("&#96;코드&#96;", table_row)
        self.assertIn("&#126;&#126;취소&#126;&#126;", table_row)
        self.assertIn("www&#46;remote.invalid", table_row)
        self.assertIn("mail&#64;remote.invalid", table_row)

    def test_game_report_neutralizes_gfm_in_heading_and_review(self):
        artifact = _game_artifact()
        artifact["baseball_projection"]["full_game"]["away_team"] = (
            "악성팀 ![원격](https://remote.invalid/pixel.png) "
            "[링크](https://remote.invalid/) **강조** _밑줄_ `코드` ~~취소~~ "
            "www.remote.invalid mail@remote.invalid <img src=x>\n# 제목"
        )

        report = render_live_game_report(artifact)
        heading = report.splitlines()[0]
        review = next(
            line for line in report.splitlines() if "예상 득점" in line
        )

        for rendered_line in (heading, review):
            for active_gfm in (
                "![원격]",
                "[링크](",
                "**강조**",
                "_밑줄_",
                "`코드`",
                "~~취소~~",
                "https://remote.invalid",
                "www.remote.invalid",
                "mail@remote.invalid",
                "<img",
                "# 제목",
            ):
                with self.subTest(line=rendered_line, active_gfm=active_gfm):
                    self.assertNotIn(active_gfm, rendered_line)
        self.assertIn(
            "악성팀 &#33;&#91;원격&#93;&#40;"
            "https&#58;//remote.invalid/pixel.png&#41;",
            heading,
        )
        self.assertIn("&lt;img src=x&gt; &#35; 제목", review)

    def test_report_neutralizes_raw_probability_mapping_keys(self):
        artifact = _game_artifact()
        attack = (
            "![원격](https://remote.invalid/pixel.png)\n"
            "**강조** `코드` mail@remote.invalid"
        )
        artifact["comparison"]["products"]["full_game_side"][
            "raw_probabilities"
        ][attack] = 0.123

        report = render_live_game_report(artifact)
        raw_line = next(
            line for line in report.splitlines() if "보조 원시 확률:" in line
        )

        for active_gfm in (
            "![원격]",
            "https://remote.invalid",
            "**강조**",
            "`코드`",
            "mail@remote.invalid",
        ):
            with self.subTest(active_gfm=active_gfm):
                self.assertNotIn(active_gfm, raw_line)
        self.assertIn("&#33;&#91;원격&#93;&#40;", raw_line)
        self.assertIn("&#42;&#42;강조&#42;&#42;", raw_line)

    def test_report_rejects_non_string_raw_probability_mapping_keys(self):
        artifact = _game_artifact()
        artifact["comparison"]["products"]["full_game_side"][
            "raw_probabilities"
        ][1] = 0.123

        with self.assertRaisesRegex(ValueError, "raw probability keys"):
            render_live_game_report(artifact)

    def test_slate_report_validates_counts_before_rendering(self):
        artifact = _game_artifact()
        for invalid_count in (
            "0\n![원격](https://remote.invalid/pixel.png)",
            True,
            -1,
        ):
            with self.subTest(invalid_count=invalid_count):
                slate = {
                    "schema_version": "v2-live-slate.v1",
                    "game_date": "2026-07-21",
                    "mode": "replay",
                    "counts": {
                        "projected": invalid_count,
                        "blocked": 0,
                        "market_partial": 0,
                    },
                    "games": {artifact["game_id"]: artifact},
                }

                with self.assertRaisesRegex(ValueError, "slate count"):
                    render_live_slate_report(slate)

    def test_slate_report_neutralizes_gfm_in_blocked_reason(self):
        attack = (
            "차단 ![원격](https://remote.invalid/pixel.png) "
            "[링크](https://remote.invalid/) **강조** _밑줄_ `코드` ~~취소~~ "
            "www.remote.invalid mail@remote.invalid <img src=x>\n- 목록"
        )
        blocked = {
            "game_id": "20260721-BLOCKED-01",
            "game_date": "2026-07-21",
            "status": "blocked",
            "market_status": "not_evaluated",
            "error": {"type": "BadInput", "message": attack},
            "shadow": {"reason": attack},
        }
        slate = {
            "schema_version": "v2-live-slate.v1",
            "game_date": "2026-07-21",
            "mode": "replay",
            "counts": {"projected": 0, "blocked": 1, "market_partial": 0},
            "games": {blocked["game_id"]: blocked},
        }

        report = render_live_slate_report(slate)
        blocked_review = next(
            line for line in report.splitlines() if "분석 차단" in line
        )

        for active_gfm in (
            "![원격]",
            "[링크](",
            "**강조**",
            "_밑줄_",
            "`코드`",
            "~~취소~~",
            "https://remote.invalid",
            "www.remote.invalid",
            "mail@remote.invalid",
            "<img",
            "- 목록",
        ):
            with self.subTest(active_gfm=active_gfm):
                self.assertNotIn(active_gfm, blocked_review)
        self.assertIn("&#42;&#42;강조&#42;&#42;", blocked_review)
        self.assertIn("&lt;img src=x&gt; &#45; 목록", blocked_review)

    def test_report_writer_rejects_symlinked_date_directory(self):
        artifact = _game_artifact()
        slate = {
            "game_date": "2026-07-21",
            "mode": "replay",
            "counts": {"projected": 1, "blocked": 0, "market_partial": 0},
            "games": {artifact["game_id"]: artifact},
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            report_root = root / "reports"
            outside = root / "outside"
            report_root.mkdir()
            outside.mkdir()
            (report_root / artifact["game_date"]).symlink_to(
                outside, target_is_directory=True
            )

            with self.assertRaises(FileExistsError):
                write_live_reports(slate, report_root)

            self.assertEqual(list(outside.iterdir()), [])

    def test_report_writer_rejects_invalid_or_inconsistent_slate_dates(self):
        artifact = _game_artifact()
        base = {
            "mode": "replay",
            "counts": {"projected": 1, "blocked": 0, "market_partial": 0},
            "games": {artifact["game_id"]: artifact},
        }
        cases = (
            ("missing", dict(base)),
            ("invalid", {**base, "game_date": "2026-7-21"}),
            ("mismatch", {**base, "game_date": "2026-07-22"}),
        )
        for label, slate in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as directory:
                with self.assertRaises(LiveInputError):
                    write_live_reports(slate, Path(directory) / "reports")

    def test_report_writer_closes_owned_root_when_second_verify_fails(self):
        artifact = _game_artifact()
        slate = {
            "game_date": "2026-07-21",
            "mode": "replay",
            "counts": {"projected": 1, "blocked": 0, "market_partial": 0},
            "games": {artifact["game_id"]: artifact},
        }
        with tempfile.TemporaryDirectory() as directory:
            report_root = Path(directory) / "reports"
            real_open = os.open
            real_close = os.close
            real_verify = PinnedReportRoot.verify
            opened_fds = set()
            verify_calls = 0

            def track_open(path, flags, mode=0o777, *, dir_fd=None):
                descriptor = real_open(path, flags, mode, dir_fd=dir_fd)
                opened_fds.add(descriptor)
                return descriptor

            def track_close(descriptor):
                try:
                    return real_close(descriptor)
                finally:
                    opened_fds.discard(descriptor)

            def fail_second_verify(store):
                nonlocal verify_calls
                verify_calls += 1
                real_verify(store)
                if verify_calls % 2 == 0:
                    raise OSError("injected second verify failure")

            try:
                with patch(
                    "analysis_tools.model_v2.live_report.os.open",
                    side_effect=track_open,
                ), patch(
                    "analysis_tools.model_v2.live_report.os.close",
                    side_effect=track_close,
                ), patch.object(
                    PinnedReportRoot,
                    "verify",
                    autospec=True,
                    side_effect=fail_second_verify,
                ):
                    for _attempt in range(12):
                        with self.assertRaisesRegex(
                            OSError, "second verify"
                        ):
                            write_live_reports(slate, report_root)
                        self.assertEqual(opened_fds, set())
            finally:
                for descriptor in tuple(opened_fds):
                    real_close(descriptor)

    def test_open_directory_closes_local_fd_after_post_open_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            real_open = os.open
            real_close = os.close
            real_fstat = os.fstat
            opened_fds = set()
            fstat_calls = 0

            def track_open(path, flags, mode=0o777, *, dir_fd=None):
                descriptor = real_open(path, flags, mode, dir_fd=dir_fd)
                opened_fds.add(descriptor)
                return descriptor

            def fail_opened_fstat(descriptor):
                nonlocal fstat_calls
                if descriptor in opened_fds:
                    fstat_calls += 1
                    if fstat_calls % 2:
                        raise OSError("injected directory fstat failure")
                    raise RuntimeError("injected directory validation failure")
                return real_fstat(descriptor)

            def track_close(descriptor):
                try:
                    return real_close(descriptor)
                finally:
                    opened_fds.discard(descriptor)

            try:
                with patch(
                    "analysis_tools.model_v2.live_report.os.open",
                    side_effect=track_open,
                ), patch(
                    "analysis_tools.model_v2.live_report.os.fstat",
                    side_effect=fail_opened_fstat,
                ), patch(
                    "analysis_tools.model_v2.live_report.os.close",
                    side_effect=track_close,
                ):
                    for attempt in range(12):
                        error_type = OSError if attempt % 2 == 0 else RuntimeError
                        message = (
                            "cannot open"
                            if error_type is OSError
                            else "validation failure"
                        )
                        with self.assertRaisesRegex(error_type, message):
                            _open_directory(root, "faulted directory")
                self.assertEqual(opened_fds, set())
            finally:
                for descriptor in tuple(opened_fds):
                    real_close(descriptor)

    def test_open_existing_child_closes_local_fd_after_post_open_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            child = root / "2026-07-21"
            child.mkdir()
            root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
            real_open = os.open
            real_close = os.close
            real_fstat = os.fstat
            opened_fds = set()
            fstat_calls = 0

            def track_open(path, flags, mode=0o777, *, dir_fd=None):
                descriptor = real_open(path, flags, mode, dir_fd=dir_fd)
                opened_fds.add(descriptor)
                return descriptor

            def fail_opened_fstat(descriptor):
                nonlocal fstat_calls
                if descriptor in opened_fds:
                    fstat_calls += 1
                    if fstat_calls % 2:
                        raise OSError("injected child fstat failure")
                    raise RuntimeError("injected child validation failure")
                return real_fstat(descriptor)

            def track_close(descriptor):
                try:
                    return real_close(descriptor)
                finally:
                    opened_fds.discard(descriptor)

            try:
                with patch(
                    "analysis_tools.model_v2.live_report.os.open",
                    side_effect=track_open,
                ), patch(
                    "analysis_tools.model_v2.live_report.os.fstat",
                    side_effect=fail_opened_fstat,
                ), patch(
                    "analysis_tools.model_v2.live_report.os.close",
                    side_effect=track_close,
                ):
                    for attempt in range(12):
                        error_type = (
                            LiveInputError
                            if attempt % 2 == 0
                            else RuntimeError
                        )
                        message = (
                            "cannot be opened safely"
                            if error_type is LiveInputError
                            else "validation failure"
                        )
                        with self.assertRaisesRegex(error_type, message):
                            _open_existing_child_directory(
                                root_fd, "2026-07-21"
                            )
                self.assertEqual(opened_fds, set())
            finally:
                for descriptor in tuple(opened_fds):
                    real_close(descriptor)
                real_close(root_fd)

    def test_pipeline_rows_bind_renderer_to_immutable_game_artifacts(self):
        fixture = _SlateFixture(mode="replay")
        self.addCleanup(fixture.cleanup)
        slate = project_live_slate(**fixture.arguments())
        game_id = "20260721-AWAY-HOME-01"
        row = slate["games"][game_id]
        artifact_path = Path(row["artifact_path"])

        self.assertEqual(slate["artifact_root"], str(fixture.output_root))
        self.assertEqual(row["artifact_schema_version"], "v2-live-game.v1")
        self.assertEqual(
            row["artifact_hash"],
            "sha256:" + hashlib.sha256(artifact_path.read_bytes()).hexdigest(),
        )

        evil = fixture.root / "evil.json"
        evil.write_text(
            json.dumps(
                {
                    "schema_version": "v2-live-game.v1",
                    "game_id": "EVIL",
                    "game_date": "2026-07-21",
                    "status": "projected",
                }
            ),
            encoding="utf-8",
        )
        row["artifact_path"] = str(evil)
        _rehash_slate(slate)
        with self.assertRaises(LiveInputError):
            write_live_reports(slate, fixture.report_root)

    def test_rehashed_blocked_row_cannot_override_artifact_truth(self):
        fixture = _SlateFixture(mode="replay", all_invalid=True)
        self.addCleanup(fixture.cleanup)
        slate = project_live_slate(**fixture.arguments())
        game_id = "20260721-AWAY-HOME-01"
        row = slate["games"][game_id]
        stale_comparison = _game_artifact()["comparison"]
        stale_comparison["v1_final_priority"][0][
            "selection"
        ] = "STALEROWV1PICK"
        stale_comparison["v2_diagnostic_priority"][0][
            "selection"
        ] = "STALEROWV2PICK"
        row.update(
            {
                "market_status": "available",
                "error": {
                    "type": "StaleRowError",
                    "message": "STALEROWTRUTHOVERRIDE",
                },
                "comparison": stale_comparison,
            }
        )
        _rehash_slate(slate)

        report = render_live_slate_report(slate)

        self.assertIn("unresolved player identity", report)
        for stale_value in (
            "STALEROWTRUTHOVERRIDE",
            "STALEROWV1PICK",
            "STALEROWV2PICK",
        ):
            with self.subTest(stale_value=stale_value):
                self.assertNotIn(stale_value, report)

    def test_rehashed_slate_rejects_counts_mismatching_artifact_statuses(self):
        fixture = _SlateFixture(mode="replay", all_invalid=True)
        self.addCleanup(fixture.cleanup)
        slate = project_live_slate(**fixture.arguments())
        slate["counts"] = {
            "projected": 1,
            "blocked": 0,
            "market_partial": 0,
        }
        _rehash_slate(slate)

        with self.assertRaisesRegex(LiveInputError, "counts"):
            write_live_reports(slate, fixture.report_root)

        self.assertEqual(list(fixture.report_root.iterdir()), [])

    def test_rehashed_slate_rejects_out_of_range_report_probabilities(self):
        for probability_kind in ("selection", "priority", "raw"):
            with self.subTest(probability_kind=probability_kind):
                fixture = _SlateFixture(mode="replay")
                try:
                    slate = project_live_slate(**fixture.arguments())
                    game_id = "20260721-AWAY-HOME-01"
                    row = slate["games"][game_id]
                    artifact_path = Path(row["artifact_path"])
                    artifact = json.loads(
                        artifact_path.read_text(encoding="utf-8")
                    )
                    comparison = artifact["comparison"]
                    if probability_kind == "selection":
                        comparison["products"]["full_game_side"][
                            "selection_probability"
                        ] = 2.0
                    elif probability_kind == "priority":
                        if not comparison["v2_diagnostic_priority"]:
                            comparison["v2_diagnostic_priority"].append(
                                {
                                    "product": "full_game_side",
                                    "selection": "HOME 승",
                                    "selection_probability": 0.5,
                                }
                            )
                        comparison["v2_diagnostic_priority"][0][
                            "selection_probability"
                        ] = -0.25
                    else:
                        comparison["products"]["full_game_side"][
                            "raw_probabilities"
                        ]["home"] = 2.0
                    encoded = (
                        json.dumps(
                            artifact,
                            ensure_ascii=False,
                            sort_keys=True,
                            separators=(",", ":"),
                            allow_nan=False,
                        )
                        + "\n"
                    ).encode("utf-8")
                    artifact_path.unlink()
                    artifact_path.write_bytes(encoded)
                    row["artifact_hash"] = (
                        "sha256:" + hashlib.sha256(encoded).hexdigest()
                    )
                    _rehash_slate(slate)

                    with self.assertRaisesRegex(
                        LiveInputError, "probability"
                    ):
                        write_live_reports(slate, fixture.report_root)

                    reports = tuple(fixture.report_root.rglob("*.md"))
                    self.assertEqual(reports, ())
                finally:
                    fixture.cleanup()

    def test_game_report_rejects_non_finite_or_invalid_probability_types(self):
        for invalid_probability in (2.0, -0.01, float("inf"), "0.5", True):
            with self.subTest(invalid_probability=invalid_probability):
                artifact = _game_artifact()
                artifact["comparison"]["products"]["full_game_side"][
                    "selection_probability"
                ] = invalid_probability

                with self.assertRaisesRegex(LiveInputError, "probability"):
                    render_live_game_report(artifact)

    def test_probability_error_blocks_all_reports_in_multi_game_slate(self):
        fixture = _SlateFixture(mode="replay", second_game=True)
        self.addCleanup(fixture.cleanup)
        slate = project_live_slate(**fixture.arguments())
        game_id = "20260721-AWAY-HOME-02"
        row = slate["games"][game_id]
        artifact_path = Path(row["artifact_path"])
        artifact = json.loads(artifact_path.read_text(encoding="utf-8"))
        artifact["comparison"]["products"]["full_game_side"][
            "selection_probability"
        ] = 2.0
        encoded = (
            json.dumps(
                artifact,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            )
            + "\n"
        ).encode("utf-8")
        artifact_path.unlink()
        artifact_path.write_bytes(encoded)
        row["artifact_hash"] = (
            "sha256:" + hashlib.sha256(encoded).hexdigest()
        )
        _rehash_slate(slate)

        with self.assertRaisesRegex(LiveInputError, "probability"):
            write_live_reports(slate, fixture.report_root)

        self.assertEqual(tuple(fixture.report_root.rglob("*.md")), ())

    def test_renderer_rejects_bound_artifact_content_or_identity_replacement(self):
        fixture = _SlateFixture(mode="replay")
        self.addCleanup(fixture.cleanup)
        slate = project_live_slate(**fixture.arguments())
        game_id = "20260721-AWAY-HOME-01"
        artifact_path = Path(slate["games"][game_id]["artifact_path"])
        artifact_path.unlink()
        artifact_path.write_text(
            json.dumps(
                {
                    "schema_version": "v2-live-game.v1",
                    "game_id": "EVIL",
                    "game_date": "2026-07-21",
                    "status": "projected",
                }
            ),
            encoding="utf-8",
        )

        with self.assertRaises(LiveInputError):
            write_live_reports(slate, fixture.report_root)

    def test_renderer_rejects_mutated_slate_row_binding(self):
        fixture = _SlateFixture(mode="replay")
        self.addCleanup(fixture.cleanup)
        slate = project_live_slate(**fixture.arguments())
        slate["games"]["20260721-AWAY-HOME-01"][
            "prospective_eligible"
        ] = True

        with self.assertRaisesRegex(LiveInputError, "slate hash"):
            write_live_reports(slate, fixture.report_root)

    def test_renderer_rejects_artifact_toctou_replacement(self):
        fixture = _SlateFixture(mode="replay")
        self.addCleanup(fixture.cleanup)
        slate = project_live_slate(**fixture.arguments())
        game_id = "20260721-AWAY-HOME-01"
        artifact_path = Path(slate["games"][game_id]["artifact_path"])
        real_read = os.read
        replaced = False

        def replace_after_read(file_descriptor, size):
            nonlocal replaced
            chunk = real_read(file_descriptor, size)
            if chunk and not replaced:
                replaced = True
                artifact_path.unlink()
                artifact_path.write_bytes(b'{"game_id":"EVIL"}\n')
            return chunk

        with patch(
            "analysis_tools.model_v2.live_report.os.read",
            side_effect=replace_after_read,
        ):
            with self.assertRaisesRegex(LiveInputError, "replaced"):
                write_live_reports(slate, fixture.report_root)

    def test_renderer_rejects_duplicate_key_json_even_with_matching_hash(self):
        fixture = _SlateFixture(mode="replay")
        self.addCleanup(fixture.cleanup)
        slate = project_live_slate(**fixture.arguments())
        game_id = "20260721-AWAY-HOME-01"
        row = slate["games"][game_id]
        artifact_path = Path(row["artifact_path"])
        encoded = (
            b'{"schema_version":"v2-live-game.v1",'
            b'"schema_version":"v2-live-game.v1",'
            b'"game_id":"20260721-AWAY-HOME-01",'
            b'"game_date":"2026-07-21","status":"projected"}\n'
        )
        artifact_path.unlink()
        artifact_path.write_bytes(encoded)
        row["artifact_hash"] = (
            "sha256:" + hashlib.sha256(encoded).hexdigest()
        )
        _rehash_slate(slate)

        with self.assertRaisesRegex(LiveInputError, "invalid JSON"):
            write_live_reports(slate, fixture.report_root)

    def test_bound_artifact_cleanup_attempts_every_owned_fd_close(self):
        fixture = _SlateFixture(mode="replay")
        self.addCleanup(fixture.cleanup)
        slate = project_live_slate(**fixture.arguments())
        real_open = os.open
        real_close = os.close
        opened_fds = []
        directory_close_attempts = []
        failed_regular_close = False

        def track_open(path, flags, mode=0o777, *, dir_fd=None):
            descriptor = real_open(path, flags, mode, dir_fd=dir_fd)
            opened_fds.append(descriptor)
            return descriptor

        def fail_first_regular_close(descriptor):
            nonlocal failed_regular_close
            opened = os.fstat(descriptor)
            is_directory = stat.S_ISDIR(opened.st_mode)
            if is_directory:
                directory_close_attempts.append(descriptor)
            real_close(descriptor)
            if not is_directory and not failed_regular_close:
                failed_regular_close = True
                raise OSError("first artifact close failure")

        try:
            with patch(
                "analysis_tools.model_v2.live_report.os.open",
                side_effect=track_open,
            ), patch(
                "analysis_tools.model_v2.live_report.os.close",
                side_effect=fail_first_regular_close,
            ):
                with self.assertRaisesRegex(
                    OSError, "first artifact close failure"
                ):
                    write_live_reports(slate, fixture.report_root)
        finally:
            for descriptor in opened_fds:
                try:
                    os.fstat(descriptor)
                except OSError:
                    continue
                real_close(descriptor)

        self.assertGreaterEqual(len(directory_close_attempts), 2)

    def test_renderer_maps_non_object_bound_json_to_live_input_error(self):
        fixture = _SlateFixture(mode="replay")
        self.addCleanup(fixture.cleanup)
        slate = project_live_slate(**fixture.arguments())
        game_id = "20260721-AWAY-HOME-01"
        row = slate["games"][game_id]
        artifact_path = Path(row["artifact_path"])
        encoded = b"[]\n"
        artifact_path.unlink()
        artifact_path.write_bytes(encoded)
        row["artifact_hash"] = (
            "sha256:" + hashlib.sha256(encoded).hexdigest()
        )
        _rehash_slate(slate)

        with self.assertRaisesRegex(LiveInputError, "must be an object"):
            write_live_reports(slate, fixture.report_root)

    def test_report_writer_never_exposes_partial_final_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            directory_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
            target = root / "report.md"
            entered_fsync = threading.Event()
            release_fsync = threading.Event()
            real_fsync = os.fsync
            calls = 0

            def stalled_fsync(file_descriptor):
                nonlocal calls
                calls += 1
                if calls == 1:
                    entered_fsync.set()
                    release_fsync.wait(5)
                return real_fsync(file_descriptor)

            try:
                with patch(
                    "analysis_tools.model_v2.live_report.os.fsync",
                    side_effect=stalled_fsync,
                ), ThreadPoolExecutor(max_workers=1) as executor:
                    future = executor.submit(
                        _write_immutable_text_at,
                        directory_fd,
                        "report.md",
                        "완전한 보고서\n" * 1024,
                    )
                    self.assertTrue(entered_fsync.wait(5))
                    try:
                        self.assertFalse(target.exists())
                    finally:
                        release_fsync.set()
                    future.result()
            finally:
                os.close(directory_fd)
            self.assertTrue(target.is_file())

    def test_report_writer_is_concurrently_idempotent_and_conflict_safe(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            directory_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                with ThreadPoolExecutor(max_workers=8) as executor:
                    outcomes = list(
                        executor.map(
                            lambda _index: _write_immutable_text_at(
                                directory_fd, "same.md", "같은 내용\n"
                            ),
                            range(8),
                        )
                    )
                self.assertEqual(outcomes, [None] * 8)
                self.assertEqual(
                    (root / "same.md").read_text(encoding="utf-8"),
                    "같은 내용\n",
                )

                barrier = threading.Barrier(2)

                def publish(text):
                    barrier.wait()
                    return _write_immutable_text_at(
                        directory_fd, "different.md", text
                    )

                with ThreadPoolExecutor(max_workers=2) as executor:
                    futures = [
                        executor.submit(publish, text)
                        for text in ("첫 내용\n", "둘째 내용\n")
                    ]
                    results = []
                    for future in futures:
                        try:
                            results.append(future.result())
                        except FileExistsError as error:
                            results.append(error)
                self.assertEqual(results.count(None), 1)
                self.assertEqual(
                    sum(isinstance(item, FileExistsError) for item in results),
                    1,
                )
                self.assertIn(
                    (root / "different.md").read_text(encoding="utf-8"),
                    {"첫 내용\n", "둘째 내용\n"},
                )
            finally:
                os.close(directory_fd)

    def test_report_writer_cleans_temp_after_write_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            directory_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                with patch(
                    "analysis_tools.model_v2.live_report.os.write",
                    side_effect=OSError("injected write failure"),
                ):
                    with self.assertRaisesRegex(OSError, "injected"):
                        _write_immutable_text_at(
                            directory_fd, "report.md", "보고서\n"
                        )
            finally:
                os.close(directory_fd)
            self.assertEqual(list(root.iterdir()), [])

    def test_report_writer_cleanup_attempts_every_owned_fd_close(self):
        artifact = _game_artifact()
        slate = {
            "game_date": "2026-07-21",
            "mode": "replay",
            "counts": {"projected": 1, "blocked": 0, "market_partial": 0},
            "games": {artifact["game_id"]: artifact},
        }
        with tempfile.TemporaryDirectory() as directory:
            report_root = Path(directory) / "reports"
            real_open = os.open
            real_close = os.close
            opened_fds = []
            directory_close_attempts = []
            failed_directory_close = False

            def track_open(path, flags, mode=0o777, *, dir_fd=None):
                descriptor = real_open(path, flags, mode, dir_fd=dir_fd)
                opened_fds.append(descriptor)
                return descriptor

            def fail_first_directory_close(descriptor):
                nonlocal failed_directory_close
                opened = os.fstat(descriptor)
                is_directory = stat.S_ISDIR(opened.st_mode)
                if is_directory:
                    directory_close_attempts.append(descriptor)
                real_close(descriptor)
                if is_directory and not failed_directory_close:
                    failed_directory_close = True
                    raise OSError("first report close failure")

            try:
                with patch(
                    "analysis_tools.model_v2.live_report.os.open",
                    side_effect=track_open,
                ), patch(
                    "analysis_tools.model_v2.live_report.os.close",
                    side_effect=fail_first_directory_close,
                ):
                    with self.assertRaisesRegex(
                        OSError, "first report close failure"
                    ):
                        write_live_reports(slate, report_root)
            finally:
                for descriptor in opened_fds:
                    try:
                        os.fstat(descriptor)
                    except OSError:
                        continue
                    real_close(descriptor)

            self.assertEqual(len(directory_close_attempts), 2)

    def test_report_writer_fails_closed_on_post_fsync_name_replacement(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            directory_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
            target = root / "report.md"
            sentinel = "교체된 파일\n"
            real_fsync = os.fsync
            replaced = False

            def replace_at_directory_fsync(file_descriptor):
                nonlocal replaced
                if (
                    not replaced
                    and stat.S_ISDIR(os.fstat(file_descriptor).st_mode)
                    and target.exists()
                ):
                    replaced = True
                    target.unlink()
                    target.write_text(sentinel, encoding="utf-8")
                return real_fsync(file_descriptor)

            try:
                with patch(
                    "analysis_tools.model_v2.live_report.os.fsync",
                    side_effect=replace_at_directory_fsync,
                ):
                    with self.assertRaises(FileExistsError):
                        _write_immutable_text_at(
                            directory_fd, "report.md", "원본 보고서\n"
                        )
            finally:
                os.close(directory_fd)
            self.assertEqual(target.read_text(encoding="utf-8"), sentinel)
            self.assertFalse(
                any(path.name.endswith(".tmp") for path in root.iterdir())
            )

    def test_report_writer_rechecks_after_final_cleanup_fsync(self):
        for preexisting in (False, True):
            with self.subTest(
                preexisting=preexisting
            ), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                target = root / "report.md"
                expected = "동일 보고서\n"
                if preexisting:
                    target.write_text(expected, encoding="utf-8")
                replacement = root / "replacement.md"
                replacement.write_text("교체된 파일\n", encoding="utf-8")
                directory_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
                real_unlink = os.unlink
                real_fsync = os.fsync
                cleanup_unlinked = False
                replaced = False

                def track_temp_cleanup(name, *, dir_fd=None):
                    nonlocal cleanup_unlinked
                    result = real_unlink(name, dir_fd=dir_fd)
                    if str(name).startswith(".report.md."):
                        cleanup_unlinked = True
                    return result

                def replace_after_final_fsync(file_descriptor):
                    nonlocal replaced
                    result = real_fsync(file_descriptor)
                    if (
                        cleanup_unlinked
                        and not replaced
                        and stat.S_ISDIR(os.fstat(file_descriptor).st_mode)
                    ):
                        replaced = True
                        os.replace(replacement, target)
                    return result

                try:
                    with patch(
                        "analysis_tools.model_v2.live_report.os.unlink",
                        side_effect=track_temp_cleanup,
                    ), patch(
                        "analysis_tools.model_v2.live_report.os.fsync",
                        side_effect=replace_after_final_fsync,
                    ):
                        with self.assertRaises(FileExistsError):
                            _write_immutable_text_at(
                                directory_fd, "report.md", expected
                            )
                finally:
                    os.close(directory_fd)
                self.assertEqual(
                    target.read_text(encoding="utf-8"), "교체된 파일\n"
                )


class LivePipelineCliTest(unittest.TestCase):
    def _run_cli(
        self,
        *arguments,
        first_five_builder=FIRST_FIVE_REVISION,
    ):
        arguments = list(arguments)
        park_trust = nullcontext()
        builder_revision = nullcontext()
        if arguments and arguments[0] == "fit-first-five-calibration":
            if "--source-training-pointer" not in arguments:
                arguments.extend((
                    "--source-training-pointer", "/tmp/task2-source/current",
                    "--frozen-pregame-root", "/tmp/task2-pregame",
                ))
            park_trust = patch(
                "analysis_tools.model_v2.cli.load_first_five_park_trust",
                return_value=SimpleNamespace(
                    source_pointer=object(), park_anchors={}, source_sha256=(),
                    consumed_files=(), input_paths=(),
                ),
            )
            builder_revision = patch(
                "analysis_tools.model_v2.cli.first_five_calibration_builder_revision",
                create=True,
                side_effect=(
                    first_five_builder
                    if isinstance(first_five_builder, BaseException)
                    else None
                ),
                return_value=(
                    None
                    if isinstance(first_five_builder, BaseException)
                    else first_five_builder
                ),
            )
        stdout = StringIO()
        stderr = StringIO()
        with (
            park_trust,
            builder_revision,
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            code = main(arguments)
        payload = json.loads(stdout.getvalue()) if stdout.getvalue().strip() else None
        return code, payload, stderr.getvalue()

    def _project_slate_lifecycle_options(self):
        parser = cli_module.build_parser()
        commands = next(
            action for action in parser._actions if action.dest == "command"
        )
        slate = commands.choices["project-slate"]
        options = {
            option
            for action in slate._actions
            for option in action.option_strings
        }
        required = {
            "--live-artifact-version",
            "--acceptance-manifest",
            "--approval-manifest",
            "--acceptance-expected-lineage",
        }
        self.assertTrue(required <= options)
        return options

    @staticmethod
    def _project_slate_arguments(
        fixture,
        *,
        output_root=None,
        report_root=None,
    ):
        return (
            "project-slate",
            "--manifest", str(fixture.manifest_path),
            "--fitted", str(fixture.fitted_path),
            "--config", str(fixture.config_path),
            "--repository-root", str(fixture.repository_root),
            "--mode", "replay",
            "--output-root", str(output_root or fixture.output_root),
            "--report-root", str(report_root or fixture.report_root),
        )

    def test_project_slate_cli_explicit_v2_forwards_independent_lifecycle_inputs(self):
        self._project_slate_lifecycle_options()
        fixture = _SlateFixture(mode="replay")
        self.addCleanup(fixture.cleanup)
        acceptance = fixture.root / "acceptance.json"
        approval = fixture.root / "approval.json"
        expected_path = fixture.root / "expected-lineage.json"
        acceptance.write_bytes(b"{}\n")
        approval.write_bytes(b"{}\n")
        expected = {
            "artifact_sha256": {
                "first_five": None,
                "handoff": None,
                "run_conversion": None,
            },
            "source_sha256": ["sha256:" + "1" * 64],
            "official_result_sha256": [],
            "config_sha256": "sha256:" + "2" * 64,
            "baseline_sha256": "sha256:" + "3" * 64,
            "cohort_sha256": "sha256:" + "4" * 64,
            "compiler_commit": "5" * 40,
            "simulator_commit": "6" * 40,
            "model_revision": "kbo-v2-fit-v1",
            "evaluator_schema_version": "calibration-acceptance.v1",
            "implementation_revision": "7" * 40,
        }
        expected_path.write_text(
            json.dumps(expected, sort_keys=True, separators=(",", ":")),
            encoding="utf-8",
        )
        projected = {
            "schema_version": "v2-live-slate.v2",
            "game_date": "2026-07-21",
            "mode": "replay",
            "counts": {"projected": 1, "blocked": 0, "market_partial": 0},
            "shadow": {"eligible": False},
            "slate_path": str(fixture.output_root / "slate.json"),
        }
        reports = {
            "report_path": str(fixture.report_root / "report.md"),
            "game_report_paths": {},
        }

        with patch(
            "analysis_tools.model_v2.cli.project_live_slate",
            return_value=projected,
        ) as project, patch(
            "analysis_tools.model_v2.cli.write_live_reports",
            return_value=reports,
        ):
            code, summary, error = self._run_cli(
                *self._project_slate_arguments(fixture),
                "--live-artifact-version", "v2",
                "--acceptance-manifest", str(acceptance),
                "--approval-manifest", str(approval),
                "--acceptance-expected-lineage", str(expected_path),
            )

        self.assertEqual((code, error), (0, ""))
        self.assertEqual(summary["schema_version"], "v2-live-slate.v2")
        project.assert_called_once_with(
            manifest_path=fixture.manifest_path,
            fitted_path=fixture.fitted_path,
            config_path=fixture.config_path,
            repository_root=fixture.repository_root,
            mode="replay",
            output_root=fixture.output_root,
            report_root=fixture.report_root,
            v1_root=None,
            shadow_start_path=None,
            live_artifact_version="v2",
            acceptance_manifest_path=acceptance,
            approval_manifest_path=approval,
            acceptance_expected_lineage=expected,
        )

    def test_project_slate_cli_rejects_incompatible_lifecycle_options_before_publication(self):
        self._project_slate_lifecycle_options()
        cases = (
            ("v1 acceptance", ("--acceptance-manifest", "acceptance.json")),
            (
                "v2 acceptance without expected lineage",
                (
                    "--live-artifact-version", "v2",
                    "--acceptance-manifest", "acceptance.json",
                ),
            ),
            (
                "v2 expected lineage without acceptance",
                (
                    "--live-artifact-version", "v2",
                    "--acceptance-expected-lineage", "expected.json",
                ),
            ),
            (
                "v2 approval without acceptance",
                (
                    "--live-artifact-version", "v2",
                    "--approval-manifest", "approval.json",
                ),
            ),
        )
        for name, lifecycle_arguments in cases:
            with self.subTest(name=name):
                fixture = _SlateFixture(mode="replay")
                self.addCleanup(fixture.cleanup)
                for filename in ("acceptance.json", "approval.json"):
                    (fixture.root / filename).write_bytes(b"{}\n")
                (fixture.root / "expected.json").write_bytes(b"{}\n")
                resolved = tuple(
                    str(fixture.root / value)
                    if value.endswith(".json")
                    else value
                    for value in lifecycle_arguments
                )

                with patch(
                    "analysis_tools.model_v2.cli.project_live_slate"
                ) as project:
                    code, payload, error = self._run_cli(
                        *self._project_slate_arguments(fixture),
                        *resolved,
                    )

                self.assertNotEqual(code, 0)
                self.assertIsNone(payload)
                self.assertIn("error:", error)
                project.assert_not_called()
                self.assertEqual(list(fixture.output_root.iterdir()), [])
                self.assertEqual(list(fixture.report_root.iterdir()), [])

    def test_project_slate_cli_reads_expected_lineage_as_strict_bounded_json_object(self):
        self._project_slate_lifecycle_options()
        malformed = {
            "invalid JSON": b"{",
            "non-object": b"[]",
            "duplicate key": b'{"value":1,"value":2}',
            "nonfinite": b'{"value":NaN}',
        }
        for name, raw in malformed.items():
            with self.subTest(name=name):
                fixture = _SlateFixture(mode="replay")
                self.addCleanup(fixture.cleanup)
                acceptance = fixture.root / "acceptance.json"
                expected_path = fixture.root / "expected.json"
                acceptance.write_bytes(b"{}\n")
                expected_path.write_bytes(raw)

                with patch(
                    "analysis_tools.model_v2.cli.project_live_slate"
                ) as project:
                    code, payload, error = self._run_cli(
                        *self._project_slate_arguments(fixture),
                        "--live-artifact-version", "v2",
                        "--acceptance-manifest", str(acceptance),
                        "--acceptance-expected-lineage", str(expected_path),
                    )

                self.assertNotEqual(code, 0)
                self.assertIsNone(payload)
                self.assertIn("expected lineage", error)
                project.assert_not_called()
                self.assertEqual(list(fixture.output_root.iterdir()), [])
                self.assertEqual(list(fixture.report_root.iterdir()), [])

        fixture = _SlateFixture(mode="replay")
        self.addCleanup(fixture.cleanup)
        acceptance = fixture.root / "acceptance.json"
        expected_path = fixture.root / "expected.json"
        acceptance.write_bytes(b"{}\n")
        expected_path.write_bytes(b'{"value":"too-large"}')
        with patch.object(
            cli_module,
            "_MAX_ACCEPTANCE_EXPECTED_LINEAGE_BYTES",
            8,
            create=True,
        ), patch(
            "analysis_tools.model_v2.cli.project_live_slate"
        ) as project:
            code, payload, error = self._run_cli(
                *self._project_slate_arguments(fixture),
                "--live-artifact-version", "v2",
                "--acceptance-manifest", str(acceptance),
                "--acceptance-expected-lineage", str(expected_path),
            )

        self.assertNotEqual(code, 0)
        self.assertIsNone(payload)
        self.assertIn("size limit", error)
        project.assert_not_called()
        self.assertEqual(list(fixture.output_root.iterdir()), [])
        self.assertEqual(list(fixture.report_root.iterdir()), [])

    def test_expected_lineage_reader_rejects_same_size_in_place_mutation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "expected.json"
            path.write_bytes(b'{"value":0}\n')
            real_read = os.read
            mutated = False

            def mutate_after_read(descriptor, size):
                nonlocal mutated
                raw = real_read(descriptor, size)
                if raw and not mutated:
                    mutated = True
                    path.write_bytes(b'{"value":1}\n')
                return raw

            with patch.object(
                cli_module.os,
                "read",
                side_effect=mutate_after_read,
            ), self.assertRaisesRegex(ValueError, "changed while reading"):
                cli_module._read_acceptance_expected_lineage(path)

    def test_expected_lineage_reader_rejects_unsafe_file_types_and_oversize(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "target.json"
            target.write_bytes(b"{}\n")
            symlink = root / "symlink.json"
            symlink.symlink_to(target)
            directory = root / "directory"
            directory.mkdir()

            for name, path in (
                ("symlink", symlink),
                ("directory", directory),
                ("device", Path("/dev/null")),
            ):
                if not path.exists() and not path.is_symlink():
                    continue
                with self.subTest(name=name), self.assertRaisesRegex(
                    ValueError,
                    "regular file|safely",
                ):
                    cli_module._read_acceptance_expected_lineage(path)

            with patch.object(
                cli_module,
                "_MAX_ACCEPTANCE_EXPECTED_LINEAGE_BYTES",
                2,
            ), self.assertRaisesRegex(ValueError, "size limit"):
                cli_module._read_acceptance_expected_lineage(target)

    def test_project_slate_cli_rejects_invalid_expected_lineage_shape_before_roots_exist(self):
        fixture = _SlateFixture(mode="replay")
        self.addCleanup(fixture.cleanup)
        acceptance = fixture.root / "acceptance.json"
        expected_path = fixture.root / "expected.json"
        output_root = fixture.root / "uncreated-output"
        report_root = fixture.root / "uncreated-reports"
        acceptance.write_bytes(b"{}\n")
        expected_path.write_bytes(b"{}\n")

        code, payload, error = self._run_cli(
            *self._project_slate_arguments(
                fixture,
                output_root=output_root,
                report_root=report_root,
            ),
            "--live-artifact-version", "v2",
            "--acceptance-manifest", str(acceptance),
            "--acceptance-expected-lineage", str(expected_path),
        )

        self.assertNotEqual(code, 0)
        self.assertIsNone(payload)
        self.assertIn("expected lineage fields are invalid", error)
        self.assertFalse(output_root.exists())
        self.assertFalse(report_root.exists())

    def test_synthetic_fixture_profile_marker_matches_documentation(self):
        evidence = json.loads(
            (LIVE_SLATE_FIXTURE / "baseball-evidence.json").read_text(
                encoding="utf-8"
            )
        )
        markers = {evidence["fixture_profile_contract"]["name"]}
        stack = [evidence]
        while stack:
            value = stack.pop()
            if isinstance(value, dict):
                if "fixture_profile" in value:
                    markers.add(value["fixture_profile"])
                stack.extend(value.values())
            elif isinstance(value, list):
                stack.extend(value)

        self.assertEqual(markers, {SYNTHETIC_MINIMUM_PROFILE})
        documentation = (
            Path(__file__).resolve().parents[2] / "docs" / "model-v2.md"
        ).read_text(encoding="utf-8")
        self.assertIn(f"`{SYNTHETIC_MINIMUM_PROFILE}`", documentation)
        self.assertNotIn("`fixture-synthetic-minimum-v1`", documentation)

    def test_fixture_preserves_original_source_hash_provenance(self):
        evidence = json.loads(
            (LIVE_SLATE_FIXTURE / "baseball-evidence.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(
            evidence["provenance"]["original_source_hashes"],
            ORIGINAL_SOURCE_HASHES,
        )

        manifest = json.loads(
            (LIVE_SLATE_FIXTURE / "manifest.json").read_text(encoding="utf-8")
        )
        fixture_hashes = {
            source["source_id"]: source["sha256"]
            for source in manifest["sources"]
        }
        self.assertNotEqual(
            fixture_hashes["final"], ORIGINAL_SOURCE_HASHES["final_snapshot"]
        )
        self.assertNotEqual(
            fixture_hashes["visual-response"],
            ORIGINAL_SOURCE_HASHES["visual_response"],
        )

        original_paths = {
            "final_snapshot": Path(
                "/Users/minhyeok/workspaces/analytical_app/data/pregame/"
                "2026-07-19/final-snapshot.json"
            ),
            "visual_response": Path(
                "/Users/minhyeok/workspaces/analytical_app/data/pregame/"
                "2026-07-19/derived/confirmed-visual-response.json"
            ),
        }
        for source_name, source_path in original_paths.items():
            if source_path.is_file():
                self.assertEqual(
                    "sha256:" + hashlib.sha256(source_path.read_bytes()).hexdigest(),
                    ORIGINAL_SOURCE_HASHES[source_name],
                )

    def test_20260719_five_game_replay_is_not_prospective(self):
        manifest_path = LIVE_SLATE_FIXTURE / "manifest.json"
        fitted_path = LIVE_SLATE_FIXTURE / "fitted.json"
        v1_root = LIVE_SLATE_FIXTURE / "v1"
        self.assertTrue(manifest_path.is_file(), "five-game fixture is missing")

        with tempfile.TemporaryDirectory() as directory:
            temporary = Path(directory)
            output_root = temporary / "predictions"
            report_root = temporary / "reports"
            output_root.mkdir()
            report_root.mkdir()
            completed = subprocess.run(
                [
                    sys.executable,
                    "tools/model_v2.py",
                    "project-slate",
                    "--manifest",
                    str(manifest_path),
                    "--fitted",
                    str(fitted_path),
                    "--config",
                    str(Path(__file__).resolve().parents[2] / "config" / "model_v2.yaml"),
                    "--repository-root",
                    str(LIVE_SLATE_FIXTURE),
                    "--v1-root",
                    str(v1_root),
                    "--mode",
                    "replay",
                    "--output-root",
                    str(output_root),
                    "--report-root",
                    str(report_root),
                ],
                cwd=Path(__file__).resolve().parents[2],
                capture_output=True,
                text=True,
                check=False,
                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            )

            self.assertEqual(completed.returncode, 0, completed.stderr)
            summary = json.loads(completed.stdout)
            self.assertEqual(
                summary["counts"],
                {"projected": 5, "blocked": 0, "market_partial": 0},
            )
            slate = json.loads(
                Path(summary["slate_path"]).read_text(encoding="utf-8")
            )
            self.assertEqual(set(slate["games"]), LIVE_SLATE_GAME_IDS)
            self.assertTrue(
                all(
                    not row["prospective_eligible"]
                    for row in slate["games"].values()
                )
            )
            self.assertFalse(tuple(temporary.rglob("enrollment.jsonl")))
            slate_report_path = Path(summary["report_path"])
            self.assertTrue(slate_report_path.is_file())
            slate_report = slate_report_path.read_text(encoding="utf-8")
            self.assertIn("## 데이터 품질 및 제한", slate_report)
            self.assertIn(SYNTHETIC_MINIMUM_REPORT, slate_report)
            self.assertIn("실제 선수 통계가 아닙니다", slate_report)
            self.assertIn("예상점수와 V2 우선순위", slate_report)
            for heading in HEADINGS:
                self.assertIn(f"## {heading}", slate_report)
            self.assertEqual(
                set(summary["game_report_paths"]), LIVE_SLATE_GAME_IDS
            )
            for game_id, path in summary["game_report_paths"].items():
                game_report_path = Path(path)
                self.assertTrue(game_report_path.is_file())
                game_report = game_report_path.read_text(encoding="utf-8")
                self.assertIn(game_id, game_report)
                self.assertIn("## 데이터 품질 및 제한", game_report)
                self.assertIn(SYNTHETIC_MINIMUM_REPORT, game_report)
                self.assertIn("실제 선수 통계가 아닙니다", game_report)
                for heading in HEADINGS:
                    self.assertIn(f"## {heading}", game_report)

                artifact = json.loads(
                    Path(slate["games"][game_id]["artifact_path"]).read_text(
                        encoding="utf-8"
                    )
                )
                expected_quality = {
                    "classification": SYNTHETIC_MINIMUM_PROFILE,
                    "limitations": [
                        "fixture_contract_only",
                        "not_historical_player_statistics",
                    ],
                    "original_source_hashes": ORIGINAL_SOURCE_HASHES,
                    "source_id": "baseball-evidence",
                    "synthetic": True,
                }
                self.assertEqual(artifact["data_quality"], expected_quality)
                self.assertEqual(
                    slate["games"][game_id]["data_quality"], expected_quality
                )

        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        for source in manifest["sources"]:
            source_bytes = (LIVE_SLATE_FIXTURE / source["path"]).read_bytes()
            self.assertEqual(
                source["sha256"],
                "sha256:" + hashlib.sha256(source_bytes).hexdigest(),
            )
        fitted_bytes = fitted_path.read_bytes()
        self.assertEqual(
            manifest["fitted_contract"]["fitted_artifact_hash"],
            "sha256:" + hashlib.sha256(fitted_bytes).hexdigest(),
        )

        fixture_text = "\n".join(
            path.read_text(encoding="utf-8")
            for path in LIVE_SLATE_FIXTURE.rglob("*.json")
        )
        for forbidden in (
            "cookie",
            "authorization",
            "bearer",
            "session",
            "browser_profile",
            "password",
            "access_token",
            "/Users/",
            "http://",
            "https://",
        ):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, fixture_text.casefold())

        for source_name in (
            "final-snapshot.json",
            "baseball-evidence.json",
            "visual-response.json",
        ):
            payload = json.loads(
                (LIVE_SLATE_FIXTURE / source_name).read_text(encoding="utf-8")
            )
            stack = [payload]
            while stack:
                value = stack.pop()
                if isinstance(value, dict):
                    if "player_id" in value:
                        self.assertTrue(
                            value["player_id"].startswith("fixture-20260719-")
                        )
                    stack.extend(value.values())
                elif isinstance(value, list):
                    stack.extend(value)

    def test_actual_frozen_profile_gap_preserves_source_in_all_reports(self):
        manifest_path = ACTUAL_PROFILE_GAP_FIXTURE / "manifest.json"
        self.assertTrue(
            manifest_path.is_file(), "actual frozen profile-gap fixture is missing"
        )
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(
            {source["source_id"] for source in manifest["sources"]},
            {"final", "actual-baseball-evidence"},
        )
        for source in manifest["sources"]:
            source_bytes = (
                ACTUAL_PROFILE_GAP_FIXTURE / source["path"]
            ).read_bytes()
            self.assertEqual(
                source["sha256"],
                "sha256:" + hashlib.sha256(source_bytes).hexdigest(),
            )
        evidence = json.loads(
            (ACTUAL_PROFILE_GAP_FIXTURE / "evidence.json").read_text(
                encoding="utf-8"
            )
        )
        final = json.loads(
            (ACTUAL_PROFILE_GAP_FIXTURE / "final.json").read_text(
                encoding="utf-8"
            )
        )
        frozen_final = json.loads(
            (LIVE_SLATE_FIXTURE / "final-snapshot.json").read_text(
                encoding="utf-8"
            )
        )
        frozen_evidence = json.loads(
            (LIVE_SLATE_FIXTURE / "baseball-evidence.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(
            {game["game_id"] for game in evidence["games"]},
            LIVE_SLATE_GAME_IDS,
        )
        final_by_id = {game["game_id"]: game for game in final["games"]}
        frozen_final_by_id = {
            game["game_id"]: game for game in frozen_final["games"]
        }
        frozen_evidence_by_id = {
            game["game_id"]: game for game in frozen_evidence["games"]
        }
        for evidence_game in evidence["games"]:
            game_id = evidence_game["game_id"]
            for side in ("away", "home"):
                for hitter in evidence_game[side]["hitters"]["players"]:
                    self.assertEqual(
                        set(hitter),
                        {"slot", "player_id", "name", "team_id"},
                    )
                self.assertEqual(
                    [
                        (row["slot"], row["name"], row["position"])
                        for row in final_by_id[game_id][f"{side}_lineup"][
                            "players"
                        ]
                    ],
                    [
                        (row["slot"], row["name"], row["position"])
                        for row in frozen_final_by_id[game_id][
                            f"{side}_lineup"
                        ]["players"]
                    ],
                )
                self.assertEqual(
                    evidence_game[side]["starter"]["profile"]["pitch_mix"],
                    frozen_evidence_by_id[game_id][side]["starter"][
                        "profile"
                    ]["pitch_mix"],
                )

        with tempfile.TemporaryDirectory() as directory:
            temporary = Path(directory)
            completed = subprocess.run(
                [
                    sys.executable,
                    "tools/model_v2.py",
                    "project-slate",
                    "--manifest",
                    str(manifest_path),
                    "--fitted",
                    str(LIVE_SLATE_FIXTURE / "fitted.json"),
                    "--config",
                    str(Path(__file__).resolve().parents[2] / "config" / "model_v2.yaml"),
                    "--repository-root",
                    str(ACTUAL_PROFILE_GAP_FIXTURE),
                    "--mode",
                    "replay",
                    "--output-root",
                    str(temporary / "predictions"),
                    "--report-root",
                    str(temporary / "reports"),
                ],
                cwd=Path(__file__).resolve().parents[2],
                capture_output=True,
                text=True,
                check=False,
                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            )

            self.assertEqual(completed.returncode, 0, completed.stderr)
            summary = json.loads(completed.stdout)
            self.assertEqual(
                summary["counts"],
                {"projected": 0, "blocked": 5, "market_partial": 0},
            )
            slate = json.loads(
                Path(summary["slate_path"]).read_text(encoding="utf-8")
            )
            self.assertEqual(set(slate["games"]), LIVE_SLATE_GAME_IDS)
            for game_id, row in slate["games"].items():
                with self.subTest(game_id=game_id):
                    self.assertEqual(row["status"], "blocked")
                    self.assertFalse(row["prospective_eligible"])
                    self.assertEqual(
                        row["error"],
                        {
                            "type": "LiveInputError",
                            "message": ACTUAL_PROFILE_GAP_REASON,
                        },
                    )
                    game_report = Path(
                        summary["game_report_paths"][game_id]
                    ).read_text(encoding="utf-8")
                    self.assertIn("## 경기별 리뷰", game_report)
                    self.assertIn(ACTUAL_PROFILE_GAP_REASON, game_report)

            slate_report = Path(summary["report_path"]).read_text(
                encoding="utf-8"
            )
            self.assertIn("## 경기별 리뷰", slate_report)
            self.assertEqual(
                slate_report.count(ACTUAL_PROFILE_GAP_REASON),
                len(LIVE_SLATE_GAME_IDS),
            )
            self.assertFalse(tuple(temporary.rglob("enrollment.jsonl")))

    def test_project_slate_cli_writes_korean_reports(self):
        fixture = _SlateFixture(mode="replay", with_v1_root=True)
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input()

        code, summary, error = self._run_cli(
            "project-slate",
            "--manifest", str(fixture.manifest_path),
            "--fitted", str(fixture.fitted_path),
            "--config", str(fixture.config_path),
            "--repository-root", str(fixture.repository_root),
            "--v1-root", str(fixture.v1_root),
            "--mode", "replay",
            "--output-root", str(fixture.output_root),
            "--report-root", str(fixture.report_root),
        )

        self.assertEqual((code, error), (0, ""))
        self.assertEqual(summary["mode"], "replay")
        self.assertEqual(summary["counts"]["projected"], 1)
        slate_path = Path(summary["slate_path"])
        self.assertTrue(slate_path.is_file())
        slate = json.loads(slate_path.read_text(encoding="utf-8"))
        self.assertEqual(slate["schema_version"], "v2-live-slate.v1")
        self.assertEqual(slate["game_date"], "2026-07-21")
        self.assertEqual(slate["mode"], "replay")
        self.assertEqual(slate["counts"], summary["counts"])
        self.assertRegex(slate["slate_hash"], r"^sha256:[0-9a-f]{64}$")
        self.assertFalse(
            slate["games"]["20260721-AWAY-HOME-01"][
                "prospective_eligible"
            ]
        )
        report_path = Path(summary["report_path"])
        self.assertTrue(report_path.is_file())
        report = report_path.read_text(encoding="utf-8")
        for heading in HEADINGS:
            self.assertIn(heading, report)
        game_report = Path(
            summary["game_report_paths"]["20260721-AWAY-HOME-01"]
        )
        self.assertTrue(game_report.is_file())
        self.assertIn("구종·구속 대응", game_report.read_text(encoding="utf-8"))

    def test_project_slate_cli_pins_report_root_across_pipeline_and_writer(self):
        for replacement_kind in ("directory", "symlink"):
            with self.subTest(replacement_kind=replacement_kind):
                fixture = _SlateFixture(mode="replay")
                self.addCleanup(fixture.cleanup)
                original_root = fixture.root / "reports-original"
                outside = fixture.root / "outside"
                outside.mkdir()

                def replace_report_root(**arguments):
                    result = project_live_slate(**arguments)
                    fixture.report_root.rename(original_root)
                    if replacement_kind == "directory":
                        fixture.report_root.mkdir()
                    else:
                        fixture.report_root.symlink_to(
                            outside, target_is_directory=True
                        )
                    return result

                with patch(
                    "analysis_tools.model_v2.cli.project_live_slate",
                    side_effect=replace_report_root,
                ):
                    code, summary, error = self._run_cli(
                        "project-slate",
                        "--manifest", str(fixture.manifest_path),
                        "--fitted", str(fixture.fitted_path),
                        "--config", str(fixture.config_path),
                        "--repository-root", str(fixture.repository_root),
                        "--mode", "replay",
                        "--output-root", str(fixture.output_root),
                        "--report-root", str(fixture.report_root),
                    )

                self.assertNotEqual(code, 0)
                self.assertIsNone(summary)
                self.assertIn("report root", error)
                self.assertEqual(list(outside.iterdir()), [])
                if replacement_kind == "directory":
                    self.assertEqual(list(fixture.report_root.iterdir()), [])

    def test_project_slate_subprocess_publishes_openable_slate_and_reports(self):
        fixture = _SlateFixture(mode="replay")
        self.addCleanup(fixture.cleanup)
        command = [
            sys.executable,
            "tools/model_v2.py",
            "project-slate",
            "--manifest",
            str(fixture.manifest_path),
            "--fitted",
            str(fixture.fitted_path),
            "--config",
            str(fixture.config_path),
            "--repository-root",
            str(fixture.repository_root),
            "--mode",
            "replay",
            "--output-root",
            str(fixture.output_root),
            "--report-root",
            str(fixture.report_root),
        ]

        completed = subprocess.run(
            command,
            cwd=Path(__file__).resolve().parents[2],
            capture_output=True,
            text=True,
            check=False,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        summary = json.loads(completed.stdout)
        slate = json.loads(
            Path(summary["slate_path"]).read_text(encoding="utf-8")
        )
        self.assertEqual(slate["counts"]["projected"], 1)
        self.assertFalse(
            slate["games"]["20260721-AWAY-HOME-01"][
                "prospective_eligible"
            ]
        )
        self.assertTrue(Path(summary["report_path"]).is_file())

    def test_project_slate_report_preserves_real_starter_metadata(self):
        fixture = _SlateFixture(mode="replay")
        self.addCleanup(fixture.cleanup)

        code, summary, error = self._run_cli(
            "project-slate",
            "--manifest", str(fixture.manifest_path),
            "--fitted", str(fixture.fitted_path),
            "--config", str(fixture.config_path),
            "--repository-root", str(fixture.repository_root),
            "--mode", "replay",
            "--output-root", str(fixture.output_root),
            "--report-root", str(fixture.report_root),
        )

        self.assertEqual((code, error), (0, ""))
        game_id = "20260721-AWAY-HOME-01"
        report = Path(summary["game_report_paths"][game_id]).read_text(
            encoding="utf-8"
        )
        artifact = json.loads(
            (fixture.output_root / "2026-07-21" / f"{game_id}.json").read_text(
                encoding="utf-8"
            )
        )
        away_detail = artifact["response_detail"]["away"]
        self.assertIn("opponent_starter", away_detail)
        self.assertEqual(
            away_detail["opponent_starter"],
            {
                "starter_id": "HOME-SP",
                "name": "HOME Starter",
                "handedness": "R",
                "main_pitches": [
                    {"pitch_type": "fastball", "usage": 0.52},
                    {"pitch_type": "slider", "usage": 0.28},
                    {"pitch_type": "changeup", "usage": 0.20},
                ],
            },
        )
        self.assertIn(
            "원정 타선: HOME Starter (우 · fastball 52.0%, "
            "slider 28.0%, changeup 20.0%)",
            report,
        )
        self.assertIn(
            "홈 타선: AWAY Starter (좌 · fastball 52.0%, "
            "slider 28.0%, changeup 20.0%)",
            report,
        )

    def test_all_blocked_slate_reports_error_without_v2_or_market_analysis(self):
        fixture = _SlateFixture(mode="replay", all_invalid=True)
        self.addCleanup(fixture.cleanup)

        code, summary, error = self._run_cli(
            "project-slate",
            "--manifest", str(fixture.manifest_path),
            "--fitted", str(fixture.fitted_path),
            "--config", str(fixture.config_path),
            "--repository-root", str(fixture.repository_root),
            "--mode", "replay",
            "--output-root", str(fixture.output_root),
            "--report-root", str(fixture.report_root),
        )

        self.assertEqual((code, error), (0, ""))
        self.assertEqual(
            summary["counts"],
            {"projected": 0, "blocked": 1, "market_partial": 0},
        )
        report = Path(summary["report_path"]).read_text(encoding="utf-8")
        self.assertIn("status=blocked", report)
        self.assertIn("LiveInputError", report)
        self.assertIn("unresolved player identity", report)
        self.assertIn("reason=game_blocked", report)
        self.assertIn("분석 안 함", report)
        self.assertNotIn("시장 기준선 미확보", report)
        self.assertNotIn("| 미확보 | V2 | 아니오 |", report)

    def test_all_blocked_cli_uses_manifest_game_date_for_report_path(self):
        fixture = _SlateFixture(mode="replay", all_invalid=True)
        self.addCleanup(fixture.cleanup)

        code, summary, error = self._run_cli(
            "project-slate",
            "--manifest", str(fixture.manifest_path),
            "--fitted", str(fixture.fitted_path),
            "--config", str(fixture.config_path),
            "--repository-root", str(fixture.repository_root),
            "--mode", "replay",
            "--output-root", str(fixture.output_root),
            "--report-root", str(fixture.report_root),
        )

        self.assertEqual((code, error), (0, ""))
        self.assertIn("game_date", summary)
        self.assertEqual(summary["game_date"], "2026-07-21")
        self.assertEqual(Path(summary["report_path"]).parent.name, "2026-07-21")

    def test_project_slate_cli_maps_live_source_and_input_errors(self):
        with tempfile.TemporaryDirectory() as directory:
            required = {
                "manifest": "manifest.json",
                "fitted": "fitted.json",
                "config": "config.yaml",
                "repository-root": ".",
                "mode": "replay",
                "output-root": "output",
                "report-root": str(Path(directory) / "reports"),
            }
            arguments = ["project-slate"]
            for name, value in required.items():
                arguments.extend((f"--{name}", value))

            for error in (
                LiveSourceError("bad source"),
                LiveInputError("bad input"),
            ):
                with self.subTest(error=type(error).__name__), patch(
                    "analysis_tools.model_v2.cli.project_live_slate",
                    side_effect=error,
                ):
                    code, payload, stderr = self._run_cli(*arguments)
                    self.assertEqual(code, EXIT_SOURCE_ERROR)
                    self.assertIsNone(payload)
                    self.assertIn(str(error), stderr)

    def test_repository_command_registry_includes_project_slate(self):
        self.assertIn("project-slate", COMMANDS)
        self.assertIn("build-first-five-monitor", COMMANDS)
        self.assertIn("calibration-preflight", COMMANDS)
        self.assertIn("fit-first-five-calibration", COMMANDS)
        self.assertIn("fit-handoff-residual", COMMANDS)
        self.assertIn("fit-run-conversion-support", COMMANDS)

    def test_fit_run_conversion_support_cli_writes_only_explicit_atomic_output(self):
        artifact = {
            "schema_version": "run-conversion-support.v1",
            "sha256": "sha256:" + "e" * 64,
        }
        generation = SimpleNamespace(
            manifest={
                "family_statuses": {"run_conversion": "ready"},
                "row_counts": {"conversion-support-training": 48},
                "exclusions": {},
            },
            rows=(),
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pointer = root / "current"
            pointer_bytes = _write_mock_calibration_pointer(pointer)
            output = root / "nested" / "run-conversion.json"
            with patch(
                "analysis_tools.model_v2.cli.run_conversion_calibration_builder_revision",
                return_value=REVISION,
            ) as builder_revision, patch(
                "analysis_tools.model_v2.cli.validate_calibration_generation",
                return_value=generation,
            ) as validate, patch(
                "analysis_tools.model_v2.cli.fit_run_conversion_support",
                return_value=artifact,
            ) as fit, patch(
                "analysis_tools.model_v2.cli.load_run_conversion_support",
                return_value=object(),
            ) as load:
                code, summary, error = self._run_cli(
                    "fit-run-conversion-support",
                    "--config", "config/model_v2.yaml",
                    "--training-pointer", str(pointer),
                    "--implementation-revision", REVISION,
                    "--seed", "20260910",
                    "--output", str(output),
                )

            self.assertEqual((code, error), (0, ""))
            self.assertEqual(summary["status"], "ready")
            self.assertEqual(summary["artifact_hash"], artifact["sha256"])
            self.assertEqual(json.loads(output.read_text(encoding="utf-8")), artifact)
            validate.assert_called_once_with(
                pointer,
                current_pointer_bytes=pointer_bytes,
                manifest_snapshot_bytes=None,
            )
            fit.assert_called_once_with((), revision=REVISION, seed=20260910)
            load.assert_called_once()
            builder_revision.assert_called_once_with(require_clean=True)

    def test_fit_run_conversion_support_cli_defers_without_output(self):
        generation = SimpleNamespace(
            manifest={
                "family_statuses": {"run_conversion": "deferred"},
                "row_counts": {"conversion-support-training": 0},
                "exclusions": {"missing_runner_advancement": 48},
            },
            rows=(),
        )
        with tempfile.TemporaryDirectory() as directory, patch(
            "analysis_tools.model_v2.cli.run_conversion_calibration_builder_revision",
            return_value=REVISION,
        ), patch(
            "analysis_tools.model_v2.cli.validate_calibration_generation",
            return_value=generation,
        ), patch(
            "analysis_tools.model_v2.cli.fit_run_conversion_support",
        ) as fit:
            output = Path(directory) / "run-conversion.json"
            pointer = Path(directory) / "current"
            _write_mock_calibration_pointer(pointer)
            code, summary, error = self._run_cli(
                "fit-run-conversion-support",
                "--config", "config/model_v2.yaml",
                "--training-pointer", str(pointer),
                "--implementation-revision", REVISION,
                "--seed", "20260910",
                "--output", str(output),
            )

            self.assertEqual((code, error), (4, ""))
            self.assertEqual(summary["status"], "deferred")
            self.assertEqual(
                summary["reason"], "run_conversion_support_coverage_insufficient"
            )
            self.assertFalse(output.exists())
            fit.assert_not_called()

    def test_fit_run_conversion_support_training_failure_defers_without_output(self):
        generation = SimpleNamespace(
            manifest={
                "family_statuses": {"run_conversion": "ready"},
                "row_counts": {"conversion-support-training": 48},
                "exclusions": {},
            },
            rows=(),
        )
        with tempfile.TemporaryDirectory() as directory, patch(
            "analysis_tools.model_v2.cli.run_conversion_calibration_builder_revision",
            return_value=REVISION,
        ), patch(
            "analysis_tools.model_v2.cli.validate_calibration_generation",
            return_value=generation,
        ), patch(
            "analysis_tools.model_v2.cli.fit_run_conversion_support",
            side_effect=RunConversionSupportFitError("insufficient"),
        ):
            output = Path(directory) / "run-conversion.json"
            pointer = Path(directory) / "current"
            _write_mock_calibration_pointer(pointer)
            code, summary, error = self._run_cli(
                "fit-run-conversion-support",
                "--config", "config/model_v2.yaml",
                "--training-pointer", str(pointer),
                "--implementation-revision", REVISION,
                "--seed", "20260910",
                "--output", str(output),
            )

            self.assertEqual((code, error), (4, ""))
            self.assertEqual(summary["status"], "deferred")
            self.assertFalse(output.exists())

    def test_fit_handoff_residual_cli_writes_only_explicit_output(self):
        artifact = {
            "schema_version": "bullpen-handoff-residual.v1",
            "sha256": "sha256:" + "d" * 64,
        }
        generation = SimpleNamespace(
            manifest={
                "family_statuses": {"handoff": "ready"},
                "row_counts": {"handoff-training": 24},
                "exclusions": {"missing_handoff_relay_interval": 2},
            },
            rows=(),
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pointer = root / "current"
            pointer_bytes = _write_mock_calibration_pointer(pointer)
            output = root / "nested" / "handoff.json"
            config_before = Path("config/model_v2.yaml").read_bytes()
            with patch(
                "analysis_tools.model_v2.cli._calibration_builder_revision",
                return_value=REVISION,
            ) as builder_revision, patch(
                "analysis_tools.model_v2.cli.validate_calibration_generation",
                return_value=generation,
            ) as validate, patch(
                "analysis_tools.model_v2.cli.fit_handoff_residual",
                return_value=artifact,
            ) as fit, patch(
                "analysis_tools.model_v2.cli.load_handoff_residual",
                return_value=object(),
            ) as load:
                code, summary, error = self._run_cli(
                    "fit-handoff-residual",
                    "--config", "config/model_v2.yaml",
                    "--training-pointer", str(pointer),
                    "--implementation-revision", REVISION,
                    "--seed", "20260910",
                    "--output", str(output),
                )

            self.assertEqual((code, error), (0, ""))
            self.assertEqual(summary["status"], "ready")
            self.assertEqual(summary["artifact_hash"], artifact["sha256"])
            self.assertEqual(json.loads(output.read_text(encoding="utf-8")), artifact)
            self.assertEqual(Path("config/model_v2.yaml").read_bytes(), config_before)
            validate.assert_called_once_with(
                pointer,
                current_pointer_bytes=pointer_bytes,
                manifest_snapshot_bytes=None,
            )
            fit.assert_called_once_with((), revision=REVISION, seed=20260910)
            load.assert_called_once()
            builder_revision.assert_called_once_with(require_clean=True)

    def test_fit_handoff_residual_cli_rejects_old_revision_without_output(self):
        old_revision = subprocess.run(
            ["git", "rev-parse", "HEAD^"],
            cwd=REPOSITORY_ROOT,
            text=True,
            capture_output=True,
            check=True,
        ).stdout.strip()
        generation = SimpleNamespace(
            manifest={"family_statuses": {"handoff": "ready"}},
            rows=(),
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pointer = root / "current"
            _write_mock_calibration_pointer(pointer)
            output = root / "handoff.json"
            with patch(
                "analysis_tools.model_v2.cli._calibration_builder_revision",
                return_value=REVISION,
            ), patch(
                "analysis_tools.model_v2.cli.validate_calibration_generation",
                return_value=generation,
            ) as validate:
                code, summary, error = self._run_cli(
                    "fit-handoff-residual",
                    "--config", "config/model_v2.yaml",
                    "--training-pointer", str(pointer),
                    "--implementation-revision", old_revision,
                    "--seed", "20260910",
                    "--output", str(output),
                )
            output_exists = output.exists()

        self.assertEqual(code, 2)
        self.assertIsNone(summary)
        self.assertIn("current calibration builder", error)
        self.assertFalse(output_exists)
        validate.assert_not_called()

    def test_fit_first_five_calibration_requires_independent_park_trust_inputs(self):
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            cli_module.build_parser().parse_args([
                "fit-first-five-calibration",
                "--config", "config/model_v2.yaml",
                "--training-pointer", "data/calibration/current",
                "--implementation-revision", FIRST_FIVE_REVISION,
                "--seed", "20260714",
                "--output", "/tmp/first-five.json",
            ])

    def test_fit_first_five_calibration_cli_writes_only_explicit_atomic_output(self):
        artifact = {
            "schema_version": "first-five-calibration.v1",
            "sha256": "sha256:" + "a" * 64,
        }
        generation = SimpleNamespace(
            manifest={
                "family_statuses": {"first_five": "ready"},
                "row_counts": {"first-five-training": 12},
                "exclusions": {"missing_inning_lines": 2},
            },
            rows=("row",),
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "nested" / "calibration.json"
            pointer_bytes = _write_mock_calibration_pointer(root / "current")
            config_before = Path("config/model_v2.yaml").read_bytes()
            with patch(
                "analysis_tools.model_v2.cli.validate_calibration_generation",
                return_value=generation,
            ) as validate, patch(
                "analysis_tools.model_v2.cli.fit_first_five_calibration",
                return_value=artifact,
            ) as fit, patch(
                "analysis_tools.model_v2.cli.load_first_five_calibration",
                return_value=object(),
            ) as load_artifact:
                code, summary, error = self._run_cli(
                    "fit-first-five-calibration",
                    "--config", "config/model_v2.yaml",
                    "--training-pointer", str(root / "current"),
                    "--implementation-revision", FIRST_FIVE_REVISION,
                    "--seed", "20260714",
                    "--output", str(output),
                )

            self.assertEqual((code, error), (0, ""))
            self.assertEqual(summary["status"], "ready")
            self.assertEqual(summary["artifact_hash"], artifact["sha256"])
            self.assertEqual(summary["row_counts"], generation.manifest["row_counts"])
            self.assertEqual(summary["exclusions"], generation.manifest["exclusions"])
            self.assertEqual(summary["output"], str(output))
            self.assertEqual(json.loads(output.read_text(encoding="utf-8")), artifact)
            self.assertEqual(Path("config/model_v2.yaml").read_bytes(), config_before)
            self.assertEqual(
                sorted(path.relative_to(root).as_posix() for path in root.rglob("*")),
                ["current", "nested", "nested/calibration.json"],
            )
            validate.assert_called_once_with(
                root / "current",
                first_five_park_anchors={},
                source_training_pointer=ANY,
                current_pointer_bytes=pointer_bytes,
                manifest_snapshot_bytes=None,
            )
            fit.assert_called_once_with(
                (), revision=FIRST_FIVE_REVISION, seed=20260714
            )
            load_artifact.assert_called_once()

    def test_fit_first_five_calibration_parses_held_config_bytes_during_aba(self):
        artifact = {
            "schema_version": "first-five-calibration.v1",
            "sha256": "sha256:" + "a" * 64,
        }
        generation = SimpleNamespace(
            manifest={
                "family_statuses": {"first_five": "ready"},
                "row_counts": {"first-five-training": 100},
                "exclusions": {},
            },
            rows=(),
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "model-v2.yaml"
            original = Path("config/model_v2.yaml").read_bytes()
            transient = original.replace(
                b"calibration_artifact_max_age_days: 365",
                b"calibration_artifact_max_age_days: 1",
            )
            self.assertNotEqual(original, transient)
            config.write_bytes(original)
            _write_mock_calibration_pointer(root / "current")
            real_load_config = cli_module.load_config

            def transient_path_parse(path):
                path.write_bytes(transient)
                try:
                    return real_load_config(path)
                finally:
                    path.write_bytes(original)

            with patch(
                "analysis_tools.model_v2.cli.load_config",
                side_effect=transient_path_parse,
            ), patch(
                "analysis_tools.model_v2.cli.validate_calibration_generation",
                return_value=generation,
            ), patch(
                "analysis_tools.model_v2.cli.fit_first_five_calibration",
                return_value=artifact,
            ), patch(
                "analysis_tools.model_v2.cli.load_first_five_calibration",
                return_value=object(),
            ) as load_artifact:
                code, summary, error = self._run_cli(
                    "fit-first-five-calibration",
                    "--config", str(config),
                    "--training-pointer", str(root / "current"),
                    "--implementation-revision", FIRST_FIVE_REVISION,
                    "--seed", "20260714",
                    "--output", str(root / "first-five.json"),
                )

            self.assertEqual((code, error), (0, ""))
            self.assertEqual(summary["status"], "ready")
            self.assertEqual(config.read_bytes(), original)
            self.assertEqual(
                load_artifact.call_args.kwargs["max_age_days"], 365
            )

    def test_fit_first_five_calibration_cli_defers_without_artifact(self):
        generation = SimpleNamespace(
            manifest={
                "family_statuses": {"first_five": "deferred"},
                "row_counts": {"first-five-training": 0},
                "exclusions": {"missing_inning_lines": 12},
            },
            rows=(),
        )
        with tempfile.TemporaryDirectory() as directory, patch(
            "analysis_tools.model_v2.cli.validate_calibration_generation",
            return_value=generation,
        ), patch(
            "analysis_tools.model_v2.cli.fit_first_five_calibration",
        ) as fit:
            output = Path(directory) / "calibration.json"
            _write_mock_calibration_pointer(Path(directory) / "current")
            existing = b'{"existing":"artifact"}\n'
            output.write_bytes(existing)
            code, summary, error = self._run_cli(
                "fit-first-five-calibration",
                "--config", "config/model_v2.yaml",
                "--training-pointer", str(Path(directory) / "current"),
                "--implementation-revision", FIRST_FIVE_REVISION,
                "--seed", "20260714",
                "--output", str(output),
            )

            self.assertEqual((code, error), (4, ""))
            self.assertEqual(summary["status"], "deferred")
            self.assertEqual(
                summary["schema_version"],
                "first-five-calibration-fit-report.v1",
            )
            self.assertEqual(
                summary["reason"], "calibration_coverage_insufficient"
            )
            self.assertIsNone(summary["artifact_hash"])
            self.assertEqual(summary["output"], str(output))
            self.assertEqual(output.read_bytes(), existing)
            self.assertNotEqual(
                summary["schema_version"], "first-five-calibration.v1"
            )
            fit.assert_not_called()

    def test_fit_first_five_calibration_cli_rejects_revision_before_coverage_deferral(self):
        generation = SimpleNamespace(
            manifest={
                "family_statuses": {"first_five": "deferred"},
                "row_counts": {"first-five-training": 0},
                "exclusions": {"missing_inning_lines": 12},
            },
            rows=(),
        )
        with tempfile.TemporaryDirectory() as directory, patch(
            "analysis_tools.model_v2.cli.validate_calibration_generation",
            return_value=generation,
        ) as validate:
            output = Path(directory) / "fit-output.json"
            _write_mock_calibration_pointer(Path(directory) / "current")
            code, summary, error = self._run_cli(
                "fit-first-five-calibration",
                "--config", "config/model_v2.yaml",
                "--training-pointer", str(Path(directory) / "current"),
                "--implementation-revision", "f" * 40,
                "--seed", "20260714",
                "--output", str(output),
            )

            self.assertEqual(code, 2)
            self.assertIsNone(summary)
            self.assertIn("resolve to a Git commit", error)
            self.assertFalse(output.exists())
            validate.assert_not_called()

    def test_fit_first_five_calibration_cli_rejects_historical_revision_before_output(self):
        generation = SimpleNamespace(
            manifest={"family_statuses": {"first_five": "deferred"}},
            rows=(),
        )
        with tempfile.TemporaryDirectory() as directory, patch(
            "analysis_tools.model_v2.cli.validate_calibration_generation",
            return_value=generation,
        ) as validate:
            root = Path(directory)
            pointer = root / "current"
            _write_mock_calibration_pointer(pointer)
            output = root / "new-parent" / "fit-output.json"

            code, summary, error = self._run_cli(
                "fit-first-five-calibration",
                "--config", "config/model_v2.yaml",
                "--training-pointer", str(pointer),
                "--implementation-revision", HISTORICAL_FIRST_FIVE_REVISION,
                "--seed", "20260714",
                "--output", str(output),
            )

            self.assertEqual(code, 2)
            self.assertIsNone(summary)
            self.assertIn("current first-five", error)
            self.assertFalse(output.parent.exists())
            validate.assert_not_called()

    def test_fit_first_five_calibration_cli_rejects_dirty_builder_before_output(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pointer = root / "current"
            _write_mock_calibration_pointer(pointer)
            output = root / "new-parent" / "fit-output.json"

            code, summary, error = self._run_cli(
                "fit-first-five-calibration",
                "--config", "config/model_v2.yaml",
                "--training-pointer", str(pointer),
                "--implementation-revision", FIRST_FIVE_REVISION,
                "--seed", "20260714",
                "--output", str(output),
                first_five_builder=FirstFiveCalibrationRevisionError(
                    "first-five calibration builder is dirty or uncommitted"
                ),
            )

            self.assertEqual(code, 2)
            self.assertIsNone(summary)
            self.assertIn("dirty or uncommitted", error)
            self.assertFalse(output.parent.exists())

    def test_fit_first_five_calibration_cli_reports_training_fit_deferral(self):
        generation = SimpleNamespace(
            manifest={
                "family_statuses": {"first_five": "ready"},
                "row_counts": {"first-five-training": 1},
                "exclusions": {},
            },
            rows=(),
        )
        with tempfile.TemporaryDirectory() as directory, patch(
            "analysis_tools.model_v2.cli.validate_calibration_generation",
            return_value=generation,
        ), patch(
            "analysis_tools.model_v2.cli.fit_first_five_calibration",
            side_effect=FirstFiveCalibrationFitError("too few games"),
        ):
            output = Path(directory) / "fit-output.json"
            _write_mock_calibration_pointer(Path(directory) / "current")
            existing = b'{"existing":"artifact"}\n'
            output.write_bytes(existing)
            code, summary, error = self._run_cli(
                "fit-first-five-calibration",
                "--config", "config/model_v2.yaml",
                "--training-pointer", str(Path(directory) / "current"),
                "--implementation-revision", FIRST_FIVE_REVISION,
                "--seed", "20260714",
                "--output", str(output),
            )

            self.assertEqual((code, error), (4, ""))
            self.assertEqual(summary["status"], "deferred")
            self.assertEqual(output.read_bytes(), existing)
            self.assertNotIn("too few games", json.dumps(summary))

    def test_fit_first_five_calibration_cli_defers_when_one_planned_fold_is_empty(self):
        generation = SimpleNamespace(
            manifest={
                "family_statuses": {"first_five": "ready"},
                "row_counts": {"first-five-training": 40},
                "exclusions": {},
            },
            rows=_partial_causal_first_five_rows(),
        )
        with tempfile.TemporaryDirectory() as directory, patch(
            "analysis_tools.model_v2.cli.validate_calibration_generation",
            return_value=generation,
        ):
            root = Path(directory)
            pointer = root / "current"
            _write_mock_calibration_pointer(pointer)
            output = root / "calibration.json"

            code, summary, error = self._run_cli(
                "fit-first-five-calibration",
                "--config", "config/model_v2.yaml",
                "--training-pointer", str(pointer),
                "--implementation-revision", FIRST_FIVE_REVISION,
                "--seed", "20260714",
                "--output", str(output),
            )

            self.assertEqual((code, error), (4, ""))
            self.assertEqual(summary["status"], "deferred")
            self.assertEqual(
                summary["reason"], "calibration_coverage_insufficient"
            )
            self.assertFalse(output.exists())

    def test_fit_first_five_calibration_cli_rejects_config_and_pointer_output_aliases(self):
        generation = SimpleNamespace(
            manifest={
                "family_statuses": {"first_five": "ready"},
                "row_counts": {"first-five-training": 40},
                "exclusions": {},
            },
            rows=(),
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "model-v2.yaml"
            config.write_bytes(Path("config/model_v2.yaml").read_bytes())
            pointer = root / "current"
            pointer_bytes = b'{"generation_id":"sentinel"}\n'
            pointer.write_bytes(pointer_bytes)
            pointer_alias = root / "pointer-output.json"
            os.link(pointer, pointer_alias)

            cases = (
                ("config", config, config, config.read_bytes()),
                ("pointer", pointer, pointer_alias, pointer_bytes),
            )
            for label, training_pointer, output, expected in cases:
                with self.subTest(label=label), patch(
                    "analysis_tools.model_v2.cli.validate_calibration_generation",
                    return_value=generation,
                ) as validate, patch(
                    "analysis_tools.model_v2.cli.fit_first_five_calibration",
                ) as fit:
                    code, summary, error = self._run_cli(
                        "fit-first-five-calibration",
                        "--config", str(config),
                        "--training-pointer", str(training_pointer),
                        "--implementation-revision", FIRST_FIVE_REVISION,
                        "--seed", "20260714",
                        "--output", str(output),
                    )

                self.assertEqual(code, 2)
                self.assertIsNone(summary)
                self.assertIn("output", error)
                self.assertEqual(output.read_bytes(), expected)
                validate.assert_not_called()
                fit.assert_not_called()

    def test_fit_first_five_calibration_pins_output_parent_before_validation(self):
        artifact = {
            "schema_version": "first-five-calibration.v1",
            "sha256": "sha256:" + "a" * 64,
        }
        generation = SimpleNamespace(
            manifest={
                "family_statuses": {"first_five": "ready"},
                "row_counts": {"first-five-training": 40},
                "exclusions": {},
            },
            rows=(),
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sensitive = root / "sensitive"
            output_parent = root / "output"
            anchored_parent = root / "anchored-output"
            sensitive.mkdir()
            output_parent.mkdir()
            config = sensitive / "model-v2.yaml"
            original_config = Path("config/model_v2.yaml").read_bytes()
            config.write_bytes(original_config)
            _write_mock_calibration_pointer(root / "current")
            output = output_parent / config.name

            def swap_output_parent(*_args, **_kwargs):
                output_parent.rename(anchored_parent)
                output_parent.symlink_to(sensitive, target_is_directory=True)
                return artifact

            with patch(
                "analysis_tools.model_v2.cli.validate_calibration_generation",
                return_value=generation,
            ), patch(
                "analysis_tools.model_v2.cli.fit_first_five_calibration",
                side_effect=swap_output_parent,
            ), patch(
                "analysis_tools.model_v2.cli.load_first_five_calibration",
                return_value=object(),
            ):
                code, summary, error = self._run_cli(
                    "fit-first-five-calibration",
                    "--config", str(config),
                    "--training-pointer", str(root / "current"),
                    "--implementation-revision", FIRST_FIVE_REVISION,
                    "--seed", "20260714",
                    "--output", str(output),
                )

            self.assertEqual(code, 2)
            self.assertIsNone(summary)
            self.assertIn("changed during secured operation", error)
            self.assertEqual(config.read_bytes(), original_config)
            self.assertFalse((anchored_parent / config.name).exists())

    def test_fit_first_five_calibration_cleans_temp_after_replace_failure(self):
        artifact = {
            "schema_version": "first-five-calibration.v1",
            "sha256": "sha256:" + "a" * 64,
        }
        generation = SimpleNamespace(
            manifest={
                "family_statuses": {"first_five": "ready"},
                "row_counts": {"first-five-training": 40},
                "exclusions": {},
            },
            rows=(),
        )
        with tempfile.TemporaryDirectory() as directory, patch(
            "analysis_tools.model_v2.cli.validate_calibration_generation",
            return_value=generation,
        ), patch(
            "analysis_tools.model_v2.cli.fit_first_five_calibration",
            return_value=artifact,
        ), patch(
            "analysis_tools.model_v2.cli.load_first_five_calibration",
            return_value=object(),
        ), patch(
            "analysis_tools.model_v2.first_five_calibration.os.replace",
            side_effect=OSError("replace failed"),
        ):
            output = Path(directory) / "output" / "calibration.json"
            _write_mock_calibration_pointer(Path(directory) / "current")
            code, summary, error = self._run_cli(
                "fit-first-five-calibration",
                "--config", "config/model_v2.yaml",
                "--training-pointer", str(Path(directory) / "current"),
                "--implementation-revision", FIRST_FIVE_REVISION,
                "--seed", "20260714",
                "--output", str(output),
            )

            self.assertEqual(code, 2)
            self.assertIsNone(summary)
            self.assertIn("replace failed", error)
            self.assertEqual(list(output.parent.iterdir()), [])

    def test_fit_first_five_calibration_cli_rejects_resolved_generation_aliases(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            generation_root = root / "generation"
            generation_root.mkdir()
            manifest_path = generation_root / "calibration-training-manifest-v1.json"
            table_path = generation_root / "first-five-training-v1.parquet"
            manifest_bytes = b'{"manifest":"sentinel"}\n'
            table_bytes = b"PAR1-sentinel"
            manifest_path.write_bytes(manifest_bytes)
            table_path.write_bytes(table_bytes)
            generation = SimpleNamespace(
                manifest_path=manifest_path,
                manifest={
                    "family_statuses": {"first_five": "ready"},
                    "row_counts": {"first-five-training": 40},
                    "exclusions": {},
                    "file_hashes": {table_path.name: "sha256:" + "a" * 64},
                },
                rows=(),
            )
            table_alias = root / "table-output.json"
            os.link(table_path, table_alias)
            _write_mock_calibration_pointer(root / "current")
            cases = (
                (manifest_path, manifest_bytes),
                (table_alias, table_bytes),
            )
            for output, expected in cases:
                with self.subTest(output=output.name), patch(
                    "analysis_tools.model_v2.cli.validate_calibration_generation",
                    return_value=generation,
                ), patch(
                    "analysis_tools.model_v2.cli.fit_first_five_calibration",
                ) as fit:
                    code, summary, error = self._run_cli(
                        "fit-first-five-calibration",
                        "--config", "config/model_v2.yaml",
                        "--training-pointer", str(root / "current"),
                        "--implementation-revision", FIRST_FIVE_REVISION,
                        "--seed", "20260714",
                        "--output", str(output),
                    )

                self.assertEqual(code, 2)
                self.assertIsNone(summary)
                self.assertIn("output", error)
                self.assertEqual(output.read_bytes(), expected)
                fit.assert_not_called()

    def test_fit_first_five_calibration_cli_validates_fitted_artifact_before_write(self):
        generation = SimpleNamespace(
            manifest={
                "family_statuses": {"first_five": "ready"},
                "row_counts": {"first-five-training": 40},
                "exclusions": {},
            },
            rows=(),
        )
        invalid_artifact = {
            "schema_version": "first-five-calibration.v1",
            "sha256": "sha256:" + "a" * 64,
        }
        with tempfile.TemporaryDirectory() as directory, patch(
            "analysis_tools.model_v2.cli.validate_calibration_generation",
            return_value=generation,
        ), patch(
            "analysis_tools.model_v2.cli.fit_first_five_calibration",
            return_value=invalid_artifact,
        ):
            output = Path(directory) / "fit-output.json"
            _write_mock_calibration_pointer(Path(directory) / "current")
            code, summary, error = self._run_cli(
                "fit-first-five-calibration",
                "--config", "config/model_v2.yaml",
                "--training-pointer", str(Path(directory) / "current"),
                "--implementation-revision", FIRST_FIVE_REVISION,
                "--seed", "20260714",
                "--output", str(output),
            )

            self.assertEqual(code, 2)
            self.assertIsNone(summary)
            self.assertIn("fields", error)
            self.assertFalse(output.exists())

    def test_fit_first_five_calibration_cli_rejects_unresolvable_revision_without_output(self):
        generation = SimpleNamespace(
            manifest={
                "family_statuses": {"first_five": "ready"},
                "row_counts": {"first-five-training": 40},
                "exclusions": {},
            },
            rows=(),
        )
        with tempfile.TemporaryDirectory() as directory, patch(
            "analysis_tools.model_v2.cli.validate_calibration_generation",
            return_value=generation,
        ), patch(
            "analysis_tools.model_v2.cli.fit_first_five_calibration",
            side_effect=FirstFiveCalibrationRevisionError(
                "implementation revision does not resolve to a Git commit"
            ),
        ):
            output = Path(directory) / "fit-output.json"
            _write_mock_calibration_pointer(Path(directory) / "current")
            code, summary, error = self._run_cli(
                "fit-first-five-calibration",
                "--config", "config/model_v2.yaml",
                "--training-pointer", str(Path(directory) / "current"),
                "--implementation-revision", "f" * 40,
                "--seed", "20260714",
                "--output", str(output),
            )

            self.assertEqual(code, 2)
            self.assertIsNone(summary)
            self.assertIn("resolve to a Git commit", error)
            self.assertFalse(output.exists())

    def test_fit_first_five_calibration_rejects_activation_arguments(self):
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            main([
                "fit-first-five-calibration",
                "--config", "config/model_v2.yaml",
                "--training-pointer", "data/calibration/current",
                "--implementation-revision", "b" * 40,
                "--seed", "20260714",
                "--output", "/tmp/first-five.json",
                "--approval-manifest", "/tmp/approval.json",
            ])

    def test_calibration_preflight_cli_forwards_explicit_roots(self):
        expected = {
            "schema_version": "calibration-preflight.v1",
            "status": "deferred",
        }
        with patch(
            "analysis_tools.model_v2.cli._run_calibration_preflight",
            return_value=expected,
        ) as preflight, patch(
            "analysis_tools.model_v2.cli.load_config",
        ) as load_config, patch(
            "analysis_tools.model_v2.cli._calibration_builder_revision",
            return_value="b" * 40,
        ) as builder_revision:
            code, summary, error = self._run_cli(
                "calibration-preflight",
                "--training-pointer", "data/training/current",
                "--source-cache", "cache/model-v2-sources",
                "--frozen-pregame-root", "data/pregame",
                "--official-postgame-root", "data/postgame",
                "--output-generation-root", "/tmp/calibration-training",
                "--output", "/tmp/calibration-preflight.json",
            )

        self.assertEqual((code, error), (4, ""))
        self.assertEqual(summary, expected)
        load_config.assert_not_called()
        builder_revision.assert_called_once_with(require_clean=True)
        arguments = preflight.call_args.kwargs
        self.assertEqual(arguments["training_pointer"], Path("data/training/current"))
        self.assertEqual(arguments["source_cache"], Path("cache/model-v2-sources"))
        self.assertEqual(
            arguments["output_generation_root"], Path("/tmp/calibration-training")
        )
        self.assertEqual(arguments["builder_revision"], "b" * 40)

    def test_repeated_error_replay_cli_pins_variant_and_explicit_artifacts(self):
        summary = {
            "schema_version": "calibration-replay-manifest.v1",
            "variant": "handoff",
            "active_components": ["handoff"],
            "sha256": "sha256:" + "a" * 64,
        }
        with patch(
            "analysis_tools.model_v2.cli.compile_repeated_error_replay",
            return_value=summary,
        ) as compile_replay, redirect_stdout(StringIO()):
            code = main([
                "replay-repeated-error-calibration",
                "--variant", "handoff",
                "--config", "config/model_v2.yaml",
                "--fitted", "data/fitted/v2-initial.json",
                "--frozen-pregame-root", "/main/data/pregame",
                "--handoff-artifact", "/tmp/handoff.json",
                "--seed", "20260714",
                "--output-root", "/tmp/replay-handoff",
            ])

        self.assertEqual(code, 0)
        arguments = compile_replay.call_args.kwargs
        self.assertEqual(arguments["variant"], "handoff")
        self.assertEqual(arguments["active_artifacts"], {
            "first_five": None,
            "handoff": Path("/tmp/handoff.json"),
            "run_conversion": None,
        })
        self.assertEqual(arguments["seed"], 20260714)

    def test_repeated_error_replay_cli_rejects_missing_or_extra_component_artifacts(self):
        common = [
            "--config", "config/model_v2.yaml",
            "--fitted", "data/fitted/v2-initial.json",
            "--frozen-pregame-root", "/main/data/pregame",
            "--seed", "20260714",
            "--output-root", "/tmp/replay",
        ]
        with redirect_stderr(StringIO()):
            missing = main([
                "replay-repeated-error-calibration",
                "--variant", "first-five",
                *common,
            ])
            extra = main([
                "replay-repeated-error-calibration",
                "--variant", "baseline",
                *common,
                "--handoff-artifact", "/tmp/handoff.json",
            ])

        self.assertEqual(missing, 2)
        self.assertEqual(extra, 2)

    def test_repeated_error_evaluator_cli_forwards_only_available_roots(self):
        report = {
            "schema_version": "repeated-error-calibration-acceptance.v1",
            "decisions": {
                "first_five": {"status": "deferred"},
                "handoff": {"status": "deferred"},
                "run_conversion": {"status": "deferred"},
                "combined": {"status": "deferred"},
            },
            "sha256": "sha256:" + "b" * 64,
        }
        with patch(
            "analysis_tools.model_v2.cli.evaluate_repeated_error_replay_roots",
            return_value=report,
        ) as evaluate_replay, redirect_stdout(StringIO()):
            code = main([
                "evaluate-repeated-error-calibration",
                "--config", "config/model_v2.yaml",
                "--fitted", "data/fitted/v2-initial.json",
                "--baseline-root", "/tmp/replay-baseline",
                "--first-five-root", "/tmp/replay-first-five",
                "--first-five-artifact", "/tmp/first-five.json",
                "--frozen-pregame-root", "/main/data/pregame",
                "--official-postgame-root", "/main/data/postgame",
                "--implementation-revision", "1" * 40,
                "--bootstrap-seed", "20260714",
                "--bootstrap-resamples", "2000",
                "--output", "/tmp/acceptance.json",
            ])

        self.assertEqual(code, 0)
        arguments = evaluate_replay.call_args.kwargs
        self.assertEqual(arguments["candidate_roots"], {
            "first_five": Path("/tmp/replay-first-five"),
            "handoff": None,
            "run_conversion": None,
            "combined": None,
        })
        self.assertEqual(arguments["fitted"], Path("data/fitted/v2-initial.json"))
        self.assertEqual(arguments["active_artifacts"], {
            "first_five": Path("/tmp/first-five.json"),
            "handoff": None,
            "run_conversion": None,
        })
        self.assertEqual(
            arguments["frozen_pregame_root"], Path("/main/data/pregame")
        )
        self.assertEqual(arguments["bootstrap_resamples"], 2000)
        self.assertEqual(arguments["output"], Path("/tmp/acceptance.json"))

    def test_repository_command_registry_includes_repeated_error_evaluation(self):
        self.assertIn("replay-repeated-error-calibration", COMMANDS)
        self.assertIn("evaluate-repeated-error-calibration", COMMANDS)

    def test_calibration_preflight_cli_rejects_dirty_or_invalid_builder_revision(self):
        arguments = (
            "calibration-preflight",
            "--training-pointer", "data/training/current",
            "--source-cache", "cache/model-v2-sources",
            "--frozen-pregame-root", "data/pregame",
            "--official-postgame-root", "data/postgame",
            "--output-generation-root", "/tmp/calibration-training",
            "--output", "/tmp/calibration-preflight.json",
        )
        for actual_revision in (
            ReferenceStatsError("builder implementation is dirty or uncommitted"),
            "not-a-commit",
        ):
            with self.subTest(actual_revision=actual_revision), patch(
                "analysis_tools.model_v2.cli._calibration_builder_revision",
                side_effect=(
                    actual_revision
                    if isinstance(actual_revision, BaseException)
                    else None
                ),
                return_value=(
                    actual_revision
                    if isinstance(actual_revision, str)
                    else None
                ),
            ), patch(
                "analysis_tools.model_v2.cli._run_calibration_preflight",
            ) as preflight:
                code, payload, error = self._run_cli(*arguments)

            self.assertEqual(code, 2)
            self.assertIsNone(payload)
            self.assertTrue(error)
            preflight.assert_not_called()

    def test_calibration_builder_revision_tracks_the_current_calibration_commit(self):
        self.assertTrue(hasattr(cli_module, "_calibration_builder_revision"))
        root = Path(cli_module.__file__).resolve().parents[2]
        current = subprocess.run(
            [
                "git",
                "log",
                "-1",
                "--format=%H",
                "--",
                *HANDOFF_CALIBRATION_BUILDER_FILES,
            ],
            cwd=root,
            text=True,
            capture_output=True,
            check=True,
        ).stdout.strip()
        old_calibration_revision = subprocess.run(
            ["git", "rev-parse", "c1bd9b0"],
            cwd=root,
            text=True,
            capture_output=True,
            check=True,
        ).stdout.strip()

        revision = cli_module._calibration_builder_revision(require_clean=False)

        self.assertEqual(revision, current)
        self.assertNotEqual(revision, old_calibration_revision)

    def test_calibration_builder_revision_tracks_handoff_residual_implementation(self):
        completed = subprocess.CompletedProcess(
            args=(),
            returncode=0,
            stdout="a" * 40 + "\n",
            stderr="",
        )
        with patch(
            "analysis_tools.model_v2.handoff_residual.subprocess.run",
            return_value=completed,
        ) as run:
            revision = cli_module._calibration_builder_revision(require_clean=False)

        self.assertEqual(revision, "a" * 40)
        command = run.call_args.args[0]
        self.assertIn("analysis_tools/model_v2/handoff_residual.py", command)

    def test_calibration_builder_revision_rejects_dirty_calibration_data(self):
        self.assertTrue(hasattr(cli_module, "_calibration_builder_revision"))
        dirty = subprocess.CompletedProcess(
            args=(),
            returncode=0,
            stdout=" M analysis_tools/model_v2/calibration_data.py\n",
            stderr="",
        )
        with patch(
            "analysis_tools.model_v2.handoff_residual.subprocess.run",
            return_value=dirty,
        ) as run, self.assertRaisesRegex(
            ReferenceStatsError, "dirty or uncommitted",
        ):
            cli_module._calibration_builder_revision(require_clean=True)

        self.assertIn(
            "analysis_tools/model_v2/calibration_data.py",
            run.call_args.args[0],
        )

    def test_calibration_builder_revision_authenticates_tool_entrypoint(self):
        self.assertTrue(hasattr(cli_module, "_calibration_builder_revision"))
        clean = subprocess.CompletedProcess(
            args=(), returncode=0, stdout="", stderr="",
        )
        revision = subprocess.CompletedProcess(
            args=(), returncode=0, stdout="c" * 40 + "\n", stderr="",
        )
        with patch(
            "analysis_tools.model_v2.handoff_residual.subprocess.run",
            side_effect=(clean, revision),
        ) as run:
            actual = cli_module._calibration_builder_revision(require_clean=True)

        self.assertEqual(actual, "c" * 40)
        self.assertEqual(run.call_count, 2)
        for call in run.call_args_list:
            paths = call.args[0]
            self.assertIn("analysis_tools/model_v2/calibration_data.py", paths)
            self.assertIn("analysis_tools/model_v2/cli.py", paths)
            self.assertIn("tools/model_v2.py", paths)
            self.assertIn("analysis_tools/model_v2/training_data.py", paths)
            self.assertIn("analysis_tools/model_v2/training_store.py", paths)
            self.assertIn("analysis_tools/model_v2/sources.py", paths)
            self.assertIn("analysis_tools/model_v2/offense.py", paths)

    def test_calibration_preflight_cli_rejects_caller_asserted_revision(self):
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            main([
                "calibration-preflight",
                "--training-pointer", "data/training/current",
                "--source-cache", "cache/model-v2-sources",
                "--frozen-pregame-root", "data/pregame",
                "--official-postgame-root", "data/postgame",
                "--output-generation-root", "/tmp/calibration-training",
                "--output", "/tmp/calibration-preflight.json",
                "--builder-revision", "f" * 40,
            ])


if __name__ == "__main__":
    unittest.main()
