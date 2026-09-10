from copy import deepcopy
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import json
import tempfile
import unittest

from analysis_tools.model_v2.audit import grade_game
from analysis_tools.model_v2.backfill import backfill_audit
from analysis_tools.model_v2.cli import main
from analysis_tools.model_v2.config import load_config
from analysis_tools.model_v2.live_input import LiveInputError
from analysis_tools.model_v2 import report as report_module
from analysis_tools.model_v2.reference_stats import validate_reference_statistics
from analysis_tools.model_v2.report import (
    audit_consistency_errors,
    write_audit_reports,
)
from analysis_tools.model_v2.live_report import (
    render_live_game_report,
    write_live_reports,
)

from tests.model_v2.test_audit import _postgame, _pregame
from tests.model_v2.test_calibration_acceptance import (
    _live_hash,
    expected_lineage,
    v2_game_artifact,
)


ROOT = Path(__file__).parents[2]
FIXTURES = ROOT / "tests" / "fixtures" / "model_v2"
REFERENCE = ROOT / "data" / "fitted" / "reference-stats-v1.json"
CONFIG = ROOT / "config" / "model_v2.yaml"


def _first_five_build():
    row = {
        "schema_version": "first-five-monitor-row.v1",
        "game_id": "20260714-LG-KT",
        "game_date": "2026-07-14",
        "model": "v1",
        "pregame_artifact_sha256": "sha256:" + "a" * 64,
        "market_line": 4.5,
        "over_probability": 0.3,
        "under_probability": 0.7,
        "push_probability": 0.0,
        "selected_direction": "under",
        "predicted_first_five_total": 4.0,
        "predicted_full_game_total": 8.0,
        "actual_first_five_total": 3,
        "actual_full_game_total": 7,
        "official_result_sha256": "sha256:" + "b" * 64,
    }
    return {
        "schema_version": "first-five-monitor-build.v1",
        "candidate_n": 2,
        "eligible_n": 1,
        "excluded_n": 1,
        "reasons": {"v2_required_fields_missing": 1},
        "exclusions": [
            {
                "game_id": row["game_id"],
                "game_date": row["game_date"],
                "model": "v2",
                "reason": "v2_required_fields_missing",
            }
        ],
        "rows": [row],
    }


def _cycle_window(traffic, damage, plate_appearances):
    return {
        "traffic": {"rate": traffic, "opportunities": plate_appearances},
        "damage": {"rate": damage, "opportunities": plate_appearances},
    }


def _cold_cycle(*, confirmed):
    return {
        "team_id": "AWAY",
        "overall": {
            "season": _cycle_window(0.350, 0.420, 900),
            "windows": {
                "30day": _cycle_window(
                    0.320 if confirmed else 0.370,
                    0.390 if confirmed else 0.450,
                    120,
                ),
                "7day": _cycle_window(0.290, 0.350, 48),
                "3day": _cycle_window(0.270, 0.330, 24),
            },
        },
        "opposing_hand": {
            "season": _cycle_window(0.340, 0.410, 420),
            "windows": {
                "30day": _cycle_window(0.300, 0.370, 38),
            },
        },
    }


class ReportTest(unittest.TestCase):
    def test_short_window_signal_suppresses_unconfirmed_cold(self):
        if not hasattr(report_module, "short_window_signal"):
            self.fail("short_window_signal reporting helper is missing")
        signal = report_module.short_window_signal(
            _cold_cycle(confirmed=False),
            minimum_plate_appearances=20,
        )

        self.assertEqual(
            set(signal),
            {
                "team_id",
                "windows",
                "samples",
                "opponent_hand_confirmation",
                "suppressed",
                "narrative_confidence",
            },
        )
        self.assertEqual(set(signal["windows"]), {"3day", "7day", "30day"})
        for row in signal["windows"].values():
            self.assertEqual(
                set(row), {"direction", "confirmation_passed"}
            )
        self.assertEqual(
            signal["samples"],
            {
                "minimum_plate_appearances": 20,
                "3day": 24,
                "7day": 48,
                "30day": 120,
                "opponent_hand_30day": 38,
            },
        )
        self.assertEqual(
            set(signal["opponent_hand_confirmation"]),
            {"window", "direction", "confirmation_passed"},
        )
        self.assertFalse(signal["windows"]["30day"]["confirmation_passed"])
        self.assertTrue(
            signal["opponent_hand_confirmation"]["confirmation_passed"]
        )
        self.assertTrue(signal["suppressed"])
        self.assertEqual(signal["narrative_confidence"], "lower_only")

    def test_short_window_signal_strictly_rejects_forged_or_invalid_values(self):
        normalizer = getattr(
            report_module, "normalize_short_window_signal", None
        )
        if normalizer is None:
            self.fail("short-window signal normalizer is missing")
        valid = report_module.short_window_signal(
            _cold_cycle(confirmed=False),
            minimum_plate_appearances=20,
        )
        corruptions = []

        unknown = deepcopy(valid)
        unknown["unknown"] = True
        corruptions.append(("unknown top-level key", unknown))

        nested_unknown = deepcopy(valid)
        nested_unknown["windows"]["3day"]["unknown"] = True
        corruptions.append(("unknown window key", nested_unknown))

        sample_unknown = deepcopy(valid)
        sample_unknown["samples"]["unknown"] = 1
        corruptions.append(("unknown sample key", sample_unknown))

        opponent_unknown = deepcopy(valid)
        opponent_unknown["opponent_hand_confirmation"]["unknown"] = True
        corruptions.append(("unknown opponent-hand key", opponent_unknown))

        missing_window = deepcopy(valid)
        missing_window["windows"].pop("7day")
        corruptions.append(("missing window", missing_window))

        nonfinite = deepcopy(valid)
        nonfinite["samples"]["3day"] = float("nan")
        corruptions.append(("nonfinite sample", nonfinite))

        inconsistent = deepcopy(valid)
        inconsistent["windows"]["30day"]["confirmation_passed"] = True
        corruptions.append(("inconsistent confirmation", inconsistent))

        opponent_inconsistent = deepcopy(valid)
        opponent_inconsistent["opponent_hand_confirmation"][
            "confirmation_passed"
        ] = False
        corruptions.append(
            ("inconsistent opponent confirmation", opponent_inconsistent)
        )

        forged = deepcopy(valid)
        forged["suppressed"] = False
        corruptions.append(("forged suppression", forged))

        for label, value in corruptions:
            with self.subTest(label=label), self.assertRaises(ValueError):
                normalizer(value)

    def test_standalone_report_records_confirmed_short_window_evidence(self):
        if not hasattr(report_module, "short_window_signal"):
            self.fail("short_window_signal reporting helper is missing")
        signal = report_module.short_window_signal(
            _cold_cycle(confirmed=True),
            minimum_plate_appearances=20,
        )
        artifact = {
            "game_id": "20260721-AWAY-HOME-01",
            "status": "projected",
            "baseball_projection": {
                "full_game": {
                    "away_team": "AWAY",
                    "home_team": "HOME",
                }
            },
        }

        report = render_live_game_report(
            artifact,
            short_window_signals={artifact["game_id"]: [signal]},
        )

        self.assertIn("short_window_signal", report)
        self.assertIn("3day=24 PA", report)
        self.assertIn("7day=48 PA", report)
        self.assertIn("30day=120 PA", report)
        self.assertIn("opponent_hand=38 PA (confirmed=true)", report)
        self.assertIn("suppressed=false", report)
        self.assertIn("narrative_confidence=lower_only", report)

    def test_empty_short_window_route_does_not_require_team_identity(self):
        artifact = {
            "game_id": "20260721-AWAY-HOME-01",
            "status": "blocked",
            "error": {"type": "LiveInputError", "message": "blocked"},
        }

        report = render_live_game_report(
            artifact,
            short_window_signals={artifact["game_id"]: ()},
        )

        self.assertIn("분석 차단", report)
        self.assertNotIn("short_window_signal", report)

    def test_short_window_signal_requires_confirmation_pa_floors(self):
        cycle = _cold_cycle(confirmed=True)
        cycle["opposing_hand"]["windows"]["30day"]["traffic"][
            "opportunities"
        ] = 19
        cycle["opposing_hand"]["windows"]["30day"]["damage"][
            "opportunities"
        ] = 19

        signal = report_module.short_window_signal(
            cycle,
            minimum_plate_appearances=20,
        )

        self.assertTrue(signal["suppressed"])
        self.assertFalse(
            signal["opponent_hand_confirmation"]["confirmation_passed"]
        )
        self.assertLess(
            signal["samples"]["opponent_hand_30day"],
            signal["samples"]["minimum_plate_appearances"],
        )

    def test_short_window_parser_matches_live_input_window_and_rate_aliases(self):
        def aliased_window(traffic, damage, plate_appearances):
            return {
                "traffic": {"avg": traffic, "n": plate_appearances},
                "damage": {
                    "observed": damage,
                    "sample": plate_appearances,
                },
            }

        aliased = {
            "team_id": "AWAY",
            "overall": {
                "season": aliased_window(0.350, 0.420, 900),
                "windows": {
                    "monthly": aliased_window(0.320, 0.390, 120),
                    "weekly": aliased_window(0.290, 0.350, 48),
                    "3-day": aliased_window(0.270, 0.330, 24),
                },
            },
            "opposing_hand": {
                "season": aliased_window(0.340, 0.410, 420),
                "windows": {
                    "monthly": aliased_window(0.300, 0.370, 38),
                },
            },
        }

        self.assertEqual(
            report_module.short_window_signal(
                aliased, minimum_plate_appearances=20
            ),
            report_module.short_window_signal(
                _cold_cycle(confirmed=True),
                minimum_plate_appearances=20,
            ),
        )

    def test_short_window_parser_rejects_duplicate_canonical_window_aliases(self):
        cycle = _cold_cycle(confirmed=True)
        cycle["overall"]["windows"]["3-day"] = deepcopy(
            cycle["overall"]["windows"]["3day"]
        )

        with self.assertRaisesRegex(ValueError, "window labels must be unique"):
            report_module.short_window_signal(
                cycle, minimum_plate_appearances=20
            )

    def test_invalid_v2_slate_leaves_no_report_artifacts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            artifact_root = root / "artifacts"
            artifact_root.mkdir()
            report_root = root / "reports"
            artifact = v2_game_artifact()
            game_id = artifact["game_id"]
            game_date = artifact["game_date"]
            artifact_date_root = artifact_root / game_date
            artifact_date_root.mkdir()
            artifact_path = artifact_date_root / f"{game_id}.json"
            artifact_path.write_text(
                json.dumps(
                    artifact,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                )
                + "\n",
                encoding="utf-8",
            )
            slate = {
                "schema_version": "v2-live-slate.v2",
                "game_date": game_date,
                "mode": "replay",
                "artifact_root": str(artifact_root),
                "projected": 1,
                "blocked": 0,
                "market_partial": 1,
                "counts": {
                    "projected": 1,
                    "blocked": 0,
                    "market_partial": 1,
                },
                "games": {
                    game_id: {
                        "game_id": game_id,
                        "status": "projected",
                        "market_status": "partial",
                        "prospective_eligible": False,
                        "artifact_path": str(artifact_path),
                        "artifact_hash": _live_hash(artifact),
                        "artifact_schema_version": "v2-live-game.v2",
                        "baseball_hash": artifact["baseball_hash"],
                        "draw_hash": artifact["draw_hash"],
                        "data_quality": {},
                        "shadow": {},
                    }
                },
                "shadow": {},
                "unknown": True,
            }
            slate["slate_hash"] = _live_hash(slate)

            with self.assertRaisesRegex(LiveInputError, "unknown"):
                write_live_reports(
                    slate,
                    report_root,
                    expected_calibration_lineage=expected_lineage(),
                    calibration_max_age_days=30,
                )

            self.assertFalse(report_root.exists())

    def test_v2_report_reader_requires_authoritative_lineage(self):
        with self.assertRaisesRegex(LiveInputError, "authoritative current"):
            render_live_game_report(v2_game_artifact())

    def test_v2_report_reader_rejects_corrupt_top_level_lineage(self):
        artifact = v2_game_artifact()
        artifact["calibration_lineage"]["config_sha256"] = (
            "sha256:" + "0" * 64
        )

        with self.assertRaisesRegex(LiveInputError, "config"):
            render_live_game_report(
                artifact,
                expected_calibration_lineage=expected_lineage(),
                calibration_max_age_days=30,
            )

    def test_report_audit_command_accepts_full_first_five_build_envelope(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            summary_path = root / "backfill-summary.json"
            build_path = root / "first-five-build.json"
            report_root = root / "reports"
            summary_path.write_text(json.dumps({"games": []}), encoding="utf-8")
            build_path.write_text(
                json.dumps(_first_five_build()), encoding="utf-8"
            )

            with redirect_stdout(StringIO()):
                code = main(
                    [
                        "report-audit",
                        "--summary",
                        str(summary_path),
                        "--first-five-monitor-build",
                        str(build_path),
                        "--output-root",
                        str(report_root),
                    ]
                )

            self.assertEqual(code, 0)
            report = json.loads(
                (report_root / "audit-summary.json").read_text(encoding="utf-8")
            )
            self.assertEqual(
                report["first_five_total_monitor"]["source_build"]["reasons"],
                {"v2_required_fields_missing": 1},
            )

    def test_standalone_report_translates_first_five_quarantine_reason(self):
        report = render_live_game_report(
            {
                "game_id": "20260714-LG-KT",
                "status": "projected",
                "comparison": {
                    "products": {
                        "first_five_total": {
                            "available": True,
                            "selection": "4.5 오버",
                            "selection_probability": 0.55,
                            "limitations": [
                                "first_five_total_calibration_pending"
                            ],
                        }
                    },
                    "agreements": {"first_five_total": "agree"},
                    "v1_final_priority": [],
                    "v2_diagnostic_priority": [],
                },
            }
        )

        self.assertIn(
            "5이닝 득점 교정 검증 중이라 통합 우선순위 제외", report
        )

    def test_reports_keep_grade_counts_independent_of_market_results(self):
        reference = validate_reference_statistics(REFERENCE)
        config = load_config(CONFIG)
        claims = json.loads((FIXTURES / "audit_cases.json").read_text())["wrong_starter_market_win"]["claims"]
        actual = {
            "home_runs_by_inning": [1, 0, 0, 0, 0, 0, 0, 0, 0],
            "away_runs_by_inning": [0, 0, 0, 0, 0, 0, 0, 0, 0],
            "home_team": {"hits": 6, "walks": 2, "hit_by_pitch": 0, "runs": 1},
            "away_team": {"hits": 5, "walks": 1, "hit_by_pitch": 0, "runs": 0},
            "home_starter": {"outs": 18, "runs": 0},
            "away_starter": {"outs": 18, "runs": 1},
            "home_reliever": {"entry_inning": 7, "outs": 9, "runs": 0},
            "away_reliever": {"entry_inning": 7, "outs": 8, "runs": 0},
            "home_base_runs": 1.0,
            "away_base_runs": 0.5,
            "home_re24": 0.1,
            "away_re24": 0.0,
        }
        pregame = _pregame(claims)
        postgame = _postgame(actual, reference.content_hash)
        audit = grade_game(pregame, postgame, reference, config)
        changed = audit.model_copy(
            update={
                "market_results": ({
                    "market_id": "full_game_total",
                    "threshold": 8.5,
                    "result": "HIT",
                    "evidence": {},
                },)
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            summary = {
                "schema_version": 1,
                "candidate_games": 1,
                "scored_games": 1,
                "excluded_games": 0,
                "grade_counts": {changed.script_grade.value: 1},
                "unscorable_components": {},
                "games": [{
                    "game_id": changed.game_id,
                    "status": "SCORED",
                    "script_grade": changed.script_grade.value,
                    "script_score": changed.script_score,
                    "primary_cause": changed.primary_cause.value,
                    "secondary_tags": list(changed.secondary_tags),
                    "exclusion_reasons": [],
                    "pregame_revision": changed.pregame_revision,
                    "postgame_revision": changed.postgame_revision,
                    "audit_revision": "sha256:" + "d" * 64,
                    "artifact_paths": {},
                }],
            }
            paths = write_audit_reports(summary, Path(directory))
            rendered = json.loads(paths.summary_json.read_text(encoding="utf-8"))
            self.assertEqual(rendered["grade_counts"], {changed.script_grade.value: 1})
            self.assertIn("candidate games: 1", paths.summary_markdown.read_text(encoding="utf-8"))
            self.assertIn("game_id", paths.games_csv.read_text(encoding="utf-8").splitlines()[0])
            self.assertIn("primary_cause", paths.causes_csv.read_text(encoding="utf-8").splitlines()[0])

    def test_reports_monitor_v1_first_five_under_from_audit_artifacts(self):
        reference = validate_reference_statistics(REFERENCE)
        config = load_config(CONFIG)
        claims = json.loads((FIXTURES / "audit_cases.json").read_text())["wrong_starter_market_win"]["claims"]
        actual = {
            "home_runs_by_inning": [0] * 9,
            "away_runs_by_inning": [0] * 9,
            "home_team": {"hits": 4, "walks": 1, "hit_by_pitch": 0, "runs": 0},
            "away_team": {"hits": 3, "walks": 1, "hit_by_pitch": 0, "runs": 0},
            "home_starter": {"outs": 18, "runs": 0},
            "away_starter": {"outs": 18, "runs": 0},
            "home_reliever": {"entry_inning": 7, "outs": 9, "runs": 0},
            "away_reliever": {"entry_inning": 7, "outs": 9, "runs": 0},
            "home_base_runs": 0.5,
            "away_base_runs": 0.4,
            "home_re24": 0.0,
            "away_re24": 0.0,
        }
        audit = grade_game(
            _pregame(claims),
            _postgame(actual, reference.content_hash),
            reference,
            config,
        ).model_copy(
            update={
                "market_results": ({
                    "market_id": "first-five-total-under",
                    "threshold": 4.5,
                    "result": "WIN",
                    "evidence": {"source_model": "V1"},
                },)
            }
        )

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            audit_path = root / "audit.json"
            audit_path.write_text(audit.model_dump_json(), encoding="utf-8")
            summary = {
                "schema_version": 1,
                "candidate_games": 1,
                "scored_games": 1,
                "excluded_games": 0,
                "grade_counts": {audit.script_grade.value: 1},
                "unscorable_components": {},
                "games": [{
                    "game_id": audit.game_id,
                    "status": "SCORED",
                    "script_grade": audit.script_grade.value,
                    "script_score": audit.script_score,
                    "primary_cause": audit.primary_cause.value,
                    "secondary_tags": list(audit.secondary_tags),
                    "exclusion_reasons": [],
                    "artifact_paths": {"audit": str(audit_path)},
                }],
            }

            paths = write_audit_reports(summary, root / "report")
            rendered = json.loads(paths.summary_json.read_text(encoding="utf-8"))
            monitor = rendered["v1_first_five_under_monitor"]

            self.assertEqual(monitor["eligible_n"], 1)
            self.assertEqual(monitor["hit"], 1)
            self.assertEqual(monitor["sample_status"], "monitoring")
            self.assertEqual(
                monitor["games"],
                [{"game_id": audit.game_id, "result": "WIN"}],
            )
            self.assertIn(
                "V1 first-five under monitor: 1/30 eligible",
                paths.summary_markdown.read_text(encoding="utf-8"),
            )

    def test_reports_authoritative_direction_aware_monitor_rows(self):
        row = {
            "schema_version": "first-five-monitor-row.v1",
            "game_id": "20260714-LG-KT",
            "game_date": "2026-07-14",
            "model": "v1",
            "pregame_artifact_sha256": "sha256:" + "a" * 64,
            "market_line": 4.5,
            "over_probability": 0.3,
            "under_probability": 0.7,
            "push_probability": 0.0,
            "selected_direction": "under",
            "predicted_first_five_total": 4.0,
            "predicted_full_game_total": 8.0,
            "actual_first_five_total": 3,
            "actual_full_game_total": 7,
            "official_result_sha256": "sha256:" + "b" * 64,
        }
        build = {
            "schema_version": "first-five-monitor-build.v1",
            "candidate_n": 2,
            "eligible_n": 1,
            "excluded_n": 1,
            "reasons": {"v2_required_fields_missing": 1},
            "exclusions": [
                {
                    "game_id": row["game_id"],
                    "game_date": row["game_date"],
                    "model": "v2",
                    "reason": "v2_required_fields_missing",
                }
            ],
            "rows": [row],
        }
        with tempfile.TemporaryDirectory() as directory:
            paths = write_audit_reports(
                {"games": [], "first_five_monitor_rows": build}, directory
            )
            rendered = json.loads(paths.summary_json.read_text(encoding="utf-8"))
            markdown = paths.summary_markdown.read_text(encoding="utf-8")

        monitor = rendered["first_five_total_monitor"]
        self.assertEqual(
            monitor["groups"]["v1"]["under"]["hit_rate"]["value"], 1.0
        )
        self.assertIn("v1_first_five_under_monitor", rendered)
        self.assertIn("## Authoritative First-Five Total Monitor", markdown)
        for model in ("V1", "V2"):
            for direction in ("over", "under", "all"):
                self.assertIn(f"| {model} | {direction} |", markdown)
        self.assertIn(
            "| V1 | under | 1.0 (n=1, excluded=0) | "
            "1.0 (n=1, excluded=0) | 1.0 (n=1, excluded=0) |",
            markdown,
        )
        self.assertIn(
            "Deprecated compatibility only - V1 first-five under monitor:",
            markdown,
        )
        self.assertEqual(
            monitor["source_build"]["exclusions"], build["exclusions"]
        )
        self.assertIn(
            "Source build: 2 candidates, 1 eligible, 1 excluded", markdown
        )
        self.assertIn("Source exclusion reasons: v2_required_fields_missing=1", markdown)

    def test_reports_do_not_label_unattributed_first_five_under_as_v1(self):
        reference = validate_reference_statistics(REFERENCE)
        config = load_config(CONFIG)
        case = json.loads((FIXTURES / "audit_cases.json").read_text())["wrong_starter_market_win"]
        audit = grade_game(
            _pregame(case["claims"]),
            _postgame(case["actual"], reference.content_hash),
            reference,
            config,
        ).model_copy(
            update={
                "market_results": ({
                    "market_id": "first-five-total-under",
                    "threshold": 4.5,
                    "result": "WIN",
                    "evidence": {},
                },)
            }
        )

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            audit_path = root / "audit.json"
            audit_path.write_text(audit.model_dump_json(), encoding="utf-8")
            paths = write_audit_reports(
                {
                    "games": [{
                        "game_id": audit.game_id,
                        "status": "SCORED",
                        "artifact_paths": {"audit": str(audit_path)},
                    }]
                },
                root / "report",
            )
            rendered = json.loads(paths.summary_json.read_text(encoding="utf-8"))

            self.assertEqual(
                rendered["v1_first_five_under_monitor"]["eligible_n"],
                0,
            )

    def test_consistency_pass_reports_differences_without_quality_waiver(self):
        reference = validate_reference_statistics(REFERENCE)
        config = load_config(CONFIG)
        claims = json.loads((FIXTURES / "audit_cases.json").read_text())["wrong_starter_market_win"]["claims"]
        actual = {
            "home_runs_by_inning": [1, 0, 0, 0, 0, 0, 0, 0, 0],
            "away_runs_by_inning": [0, 0, 0, 0, 0, 0, 0, 0, 0],
            "home_team": {"hits": 6, "walks": 2, "hit_by_pitch": 0, "runs": 1},
            "away_team": {"hits": 5, "walks": 1, "hit_by_pitch": 0, "runs": 0},
            "home_starter": {"outs": 18, "runs": 0},
            "away_starter": {"outs": 18, "runs": 1},
            "home_reliever": {"entry_inning": 7, "outs": 9, "runs": 0},
            "away_reliever": {"entry_inning": 7, "outs": 8, "runs": 0},
            "home_base_runs": 1.0,
            "away_base_runs": 0.5,
            "home_re24": 0.1,
            "away_re24": 0.0,
        }
        first_pregame = _pregame(claims).model_copy(update={"game_id": "20260709-AWAY-HOME"})
        second_pregame = _pregame(claims).model_copy(update={"game_id": "20260709-AWAY2-HOME2"})
        first_postgame = _postgame(actual, reference.content_hash).model_copy(update={"game_id": first_pregame.game_id})
        second_postgame = _postgame(actual, reference.content_hash).model_copy(update={"game_id": second_pregame.game_id})
        first = grade_game(first_pregame, first_postgame, reference, config)
        second = grade_game(second_pregame, second_postgame, reference, config).model_copy(
            update={"primary_cause": "starter", "secondary_tags": ("variance_tag",)}
        )
        errors = audit_consistency_errors(
            ((first_pregame, first_postgame, first), (second_pregame, second_postgame, second))
        )
        self.assertTrue(any("primary_cause" in error for error in errors))
        self.assertTrue(any("secondary_tags" in error for error in errors))


if __name__ == "__main__":
    unittest.main()
