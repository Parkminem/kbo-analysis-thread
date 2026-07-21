import json
from pathlib import Path
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from unittest.mock import patch

from analysis_tools.model_v2.cli import EXIT_SOURCE_ERROR, main
from analysis_tools.model_v2.live_input import LiveInputError
from analysis_tools.model_v2.live_report import (
    render_live_game_report,
    render_live_slate_report,
    write_live_reports,
)
from analysis_tools.model_v2.live_sources import LiveSourceError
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


def _game_artifact():
    return {
        "schema_version": "v2-live-game.v1",
        "game_id": "20260721-AWAY-HOME-01",
        "game_date": "2026-07-21",
        "status": "projected",
        "market_status": "available",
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

    def test_report_escapes_markdown_table_values(self):
        artifact = _game_artifact()
        artifact["response_detail"]["away"]["lineup"][0]["name"] = "A|B\n타자"

        report = render_live_game_report(artifact)

        self.assertIn("A\\|B 타자", report)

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


class LivePipelineCliTest(unittest.TestCase):
    def _run_cli(self, *arguments):
        stdout = StringIO()
        stderr = StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(list(arguments))
        payload = json.loads(stdout.getvalue()) if stdout.getvalue().strip() else None
        return code, payload, stderr.getvalue()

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
        required = {
            "manifest": "manifest.json",
            "fitted": "fitted.json",
            "config": "config.yaml",
            "repository-root": ".",
            "mode": "replay",
            "output-root": "output",
            "report-root": "report",
        }
        arguments = ["project-slate"]
        for name, value in required.items():
            arguments.extend((f"--{name}", value))

        for error in (LiveSourceError("bad source"), LiveInputError("bad input")):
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


if __name__ == "__main__":
    unittest.main()
