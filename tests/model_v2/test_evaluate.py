import json
from pathlib import Path
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO

from analysis_tools.model_v2.cli import build_parser, main
from analysis_tools.model_v2.evaluate import (
    brier_score,
    evaluate_games,
    mean_absolute_error,
)
from analysis_tools.model_v2.training_data import (
    build_training_rows,
    load_normalized_history,
    write_training_dataset,
)


FIXTURE = Path(__file__).parents[1] / "fixtures" / "model_v2" / "evaluation_games.jsonl"
HISTORY = Path(__file__).parents[1] / "fixtures" / "model_v2" / "historical_games.jsonl"


def _first_five_build():
    row = {
        "schema_version": "first-five-monitor-row.v1",
        "game_id": "20260714-LG-KT",
        "game_date": "2026-07-14",
        "model": "v2",
        "pregame_artifact_sha256": "sha256:" + "a" * 64,
        "market_line": 4.5,
        "over_probability": 0.6,
        "under_probability": 0.4,
        "push_probability": 0.0,
        "selected_direction": "over",
        "predicted_first_five_total": 5.1,
        "predicted_full_game_total": 8.9,
        "actual_first_five_total": 6,
        "actual_full_game_total": 9,
        "official_result_sha256": "sha256:" + "b" * 64,
    }
    return {
        "schema_version": "first-five-monitor-build.v1",
        "candidate_n": 2,
        "eligible_n": 1,
        "excluded_n": 1,
        "reasons": {"v1_required_fields_missing": 1},
        "exclusions": [
            {
                "game_id": row["game_id"],
                "game_date": row["game_date"],
                "model": "v1",
                "reason": "v1_required_fields_missing",
            }
        ],
        "rows": [row],
    }


class MetricPrimitiveTest(unittest.TestCase):
    def test_mae_and_brier_are_hand_computable(self):
        self.assertAlmostEqual(mean_absolute_error([4.0, 2.0], [5, 0]), 1.5)
        self.assertAlmostEqual(brier_score([0.8, 0.3], [1, 0]), 0.065)


class EvaluationContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with FIXTURE.open(encoding="utf-8") as handle:
            cls.games = [json.loads(line) for line in handle if line.strip()]

    def test_metrics_have_values_denominators_and_reasons(self):
        report = evaluate_games(self.games)

        metric = report["metrics"]["v2_run_mae"]
        self.assertEqual(set(metric), {"value", "eligible_n", "excluded_n", "reasons"})
        self.assertEqual(metric["eligible_n"], 4)
        self.assertEqual(report["denominators"], {"candidate_n": 3, "scored_n": 2, "excluded_n": 1})
        self.assertIn("missing_pregame", metric["reasons"])
        self.assertIn("baseline_run_mae", report["metrics"])
        self.assertIn("baseline_win_brier", report["metrics"])
        calibration = report["calibration"]["v2_win"]
        self.assertEqual(set(calibration), {"value", "eligible_n", "excluded_n", "reasons"})
        self.assertEqual(calibration["eligible_n"], 2)

    def test_v1_only_enters_metrics_for_fields_it_emitted(self):
        report = evaluate_games(self.games)

        self.assertEqual(report["metrics"]["v1_score_mae"]["eligible_n"], 1)
        self.assertEqual(report["metrics"]["v1_win_brier"]["eligible_n"], 1)
        self.assertEqual(report["metrics"]["v1_uo_brier"]["eligible_n"], 1)
        self.assertEqual(report["metrics"]["v1_score_mae"]["excluded_n"], 2)

    def test_script_grade_market_hit_and_transfer_are_separate(self):
        report = evaluate_games(self.games)

        self.assertEqual(report["script_distribution"], {"A": 1, "C": 1})
        self.assertEqual(report["market_results"]["total"]["hit"], 1)
        self.assertEqual(report["market_results"]["total"]["eligible_n"], 2)
        self.assertIn("correct_total_wrong_source", report["metrics"])
        self.assertIn("first_five_full_game_transfer_mae", report["metrics"])

    def test_v1_first_five_under_stays_in_monitoring_until_thirty_results(self):
        rows = [
            {
                "game_id": f"monitor-{index}",
                "status": "scored",
                "actual": {},
                "v2": {},
                "v1": {"totals": {"first_five": "under"}},
                "market": {"first_five_total_hit": index % 2 == 0},
            }
            for index in range(30)
        ]

        provisional = evaluate_games(rows[:29])["market_results"][
            "v1_first_five_under"
        ]
        ready = evaluate_games(rows)["market_results"][
            "v1_first_five_under"
        ]

        self.assertEqual(provisional["sample_status"], "monitoring")
        self.assertEqual(provisional["minimum_sample_size"], 30)
        self.assertEqual(ready["sample_status"], "review_ready")
        self.assertEqual(ready["eligible_n"], 30)

    def test_direction_aware_first_five_monitor_is_authoritative(self):
        row = {
            "schema_version": "first-five-monitor-row.v1",
            "game_id": "20260714-LG-KT",
            "game_date": "2026-07-14",
            "model": "v2",
            "pregame_artifact_sha256": "sha256:" + "a" * 64,
            "market_line": 4.5,
            "over_probability": 0.6,
            "under_probability": 0.4,
            "push_probability": 0.0,
            "selected_direction": "over",
            "predicted_first_five_total": 5.1,
            "predicted_full_game_total": 8.9,
            "actual_first_five_total": 6,
            "actual_full_game_total": 9,
            "official_result_sha256": "sha256:" + "b" * 64,
        }

        build = {
            "schema_version": "first-five-monitor-build.v1",
            "candidate_n": 2,
            "eligible_n": 1,
            "excluded_n": 1,
            "reasons": {"v1_required_fields_missing": 1},
            "exclusions": [
                {
                    "game_id": row["game_id"],
                    "game_date": row["game_date"],
                    "model": "v1",
                    "reason": "v1_required_fields_missing",
                }
            ],
            "rows": [row],
        }

        report = evaluate_games([], first_five_monitor_rows=build)

        monitor = report["first_five_total_monitor"]
        self.assertEqual(
            monitor["schema_version"], "first_five_total_monitor.v1"
        )
        self.assertEqual(
            monitor["groups"]["v2"]["over"]["hit_rate"]["value"], 1.0
        )
        self.assertEqual(
            monitor["source_build"]["reasons"],
            {"v1_required_fields_missing": 1},
        )
        self.assertEqual(monitor["source_build"]["excluded_n"], 1)
        self.assertIn("v1_first_five_under", report["market_results"])

    def test_fit_and_evaluate_commands_are_registered(self):
        fit_args = build_parser().parse_args([
            "fit",
            "--config", "config/model_v2.yaml",
            "--training-root", "data/training",
            "--training-through-season", "2025",
            "--validation-start", "2026-01-01",
            "--validation-end", "2026-06-18",
            "--output", "data/fitted/v2-initial.json",
        ])
        evaluate_args = build_parser().parse_args([
            "evaluate",
            "--predictions", str(FIXTURE),
            "--postgame", str(FIXTURE),
            "--v1", str(FIXTURE),
            "--enrollment", str(FIXTURE),
            "--output", "reports/model_v2/evaluation.json",
        ])

        self.assertEqual(fit_args.command, "fit")
        self.assertEqual(evaluate_args.command, "evaluate")

    def test_evaluate_command_writes_denominator_aware_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "evaluation.json"
            stdout = StringIO()
            with redirect_stdout(stdout):
                code = main([
                    "evaluate",
                    "--predictions", str(FIXTURE),
                    "--postgame", str(FIXTURE),
                    "--v1", str(FIXTURE),
                    "--enrollment", str(FIXTURE),
                    "--output", str(output),
                ])

            self.assertEqual(code, 0)
            self.assertEqual(json.loads(output.read_text(encoding="utf-8"))["denominators"]["candidate_n"], 3)

    def test_evaluate_command_accepts_full_first_five_build_envelope(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output = root / "evaluation.json"
            build_path = root / "first-five-build.json"
            build_path.write_text(
                json.dumps(_first_five_build()), encoding="utf-8"
            )
            with redirect_stdout(StringIO()):
                code = main(
                    [
                        "evaluate",
                        "--predictions",
                        str(FIXTURE),
                        "--postgame",
                        str(FIXTURE),
                        "--v1",
                        str(FIXTURE),
                        "--enrollment",
                        str(FIXTURE),
                        "--first-five-monitor-build",
                        str(build_path),
                        "--output",
                        str(output),
                    ]
                )

            self.assertEqual(code, 0)
            report = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(
                report["first_five_total_monitor"]["source_build"]["reasons"],
                {"v1_required_fields_missing": 1},
            )

    def test_fit_reads_published_training_dataset_and_records_validation_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "training"
            dataset = build_training_rows(
                load_normalized_history(HISTORY), regular_season_only=True
            )
            write_training_dataset(dataset, root, builder_commit="a" * 40)
            fitted = Path(tmp) / "v2-initial.json"

            stdout = StringIO()
            with redirect_stdout(stdout):
                code = main([
                    "fit",
                    "--config", "config/model_v2.yaml",
                    "--training-root", str(root),
                    "--training-through-season", "2025",
                    "--validation-start", "2026-06-20",
                    "--validation-end", "2026-06-20",
                    "--output", str(fitted),
                ])

            self.assertEqual(code, 0)
            payload = json.loads(fitted.read_text(encoding="utf-8"))
            provenance = payload["metrics"]["provenance"]
            self.assertEqual(provenance["validation_date_range"], {
                "start": "2026-06-20",
                "end": "2026-06-20",
            })
            self.assertGreater(provenance["validation_row_count"], 0)

    def test_fit_rejects_overlapping_training_and_validation_windows(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "training"
            dataset = build_training_rows(
                load_normalized_history(HISTORY), regular_season_only=True
            )
            write_training_dataset(dataset, root, builder_commit="a" * 40)
            fitted = Path(tmp) / "v2-initial.json"

            stderr = StringIO()
            with redirect_stderr(stderr):
                code = main([
                    "fit",
                    "--config", "config/model_v2.yaml",
                    "--training-root", str(root),
                    "--training-through-season", "2025",
                    "--validation-start", "2025-05-17",
                    "--validation-end", "2025-05-17",
                    "--output", str(fitted),
                ])

            self.assertEqual(code, 2)
            self.assertIn("validation window must start after training window", stderr.getvalue())
            self.assertFalse(fitted.exists())


if __name__ == "__main__":
    unittest.main()
