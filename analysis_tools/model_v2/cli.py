"""Command-line entry points for KBO model V2 source caching and preflight."""

from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, Mapping

from analysis_tools.model_v2.reference_stats import (
    ReferenceStatsError,
    build_reference_statistics,
    validate_reference_statistics,
    write_reference_statistics,
)
from analysis_tools.model_v2.backfill import (
    BackfillError,
    backfill_audit,
    build_manifest,
)
from analysis_tools.model_v2.report import validate_audit, write_audit_reports
from analysis_tools.model_v2.audit import grade_game
from analysis_tools.model_v2.context import project_game_context
from analysis_tools.model_v2.identities import IdentityError, IdentityRegistry
from analysis_tools.model_v2.market import (
    MarketThresholdError,
    build_threshold_snapshot,
    load_threshold_snapshot,
    run_projection,
    write_threshold_snapshot,
)
from analysis_tools.model_v2.config import load_config, load_config_bytes
from analysis_tools.model_v2.calibration_data import (
    ConversionSupportTrainingRow,
    FirstFiveTrainingRow,
    HandoffTrainingRow,
    _run_calibration_preflight,
    load_first_five_park_trust,
    validate_calibration_generation,
)
from analysis_tools.model_v2.handoff_residual import (
    HandoffResidualFitError,
    HandoffResidualRevisionError,
    calibration_builder_revision,
    fit_handoff_residual,
    load_handoff_residual,
    open_handoff_residual_output,
)
from analysis_tools.model_v2.run_conversion_support import (
    RunConversionSupportFitError,
    RunConversionSupportRevisionError,
    calibration_builder_revision as run_conversion_calibration_builder_revision,
    fit_run_conversion_support,
    load_run_conversion_support,
    open_run_conversion_support_output,
)
from analysis_tools.model_v2.first_five_calibration import (
    FirstFiveCalibrationFitError,
    FirstFiveCalibrationRevisionError,
    calibration_builder_revision as first_five_calibration_builder_revision,
    fit_first_five_calibration,
    load_first_five_calibration,
    open_first_five_calibration_output,
    resolve_first_five_calibration_revision,
)
from analysis_tools.model_v2.calibration_acceptance import (
    compile_repeated_error_replay,
)
from analysis_tools.model_v2.evaluate import (
    evaluate_games,
    evaluate_repeated_error_replay_roots,
    load_evaluation_games,
)
from analysis_tools.model_v2.first_five_monitor import (
    build_first_five_monitor_rows,
    load_first_five_monitor_build,
    validate_first_five_monitor_build,
)
from analysis_tools.model_v2.fit import fit_model, load_training_rows, serialize_fitted_artifact
from analysis_tools.model_v2.live_input import LiveInputError
from analysis_tools.model_v2.live_pipeline import (
    _read_pinned_bounded_regular_file,
    project_live_slate,
    validate_live_artifact_request,
)
from analysis_tools.model_v2.live_report import PinnedReportRoot, write_live_reports
from analysis_tools.model_v2.live_sources import LiveSourceError
from analysis_tools.model_v2.v1_shadow import (
    ShadowValidationError,
    capture_v1_artifact,
    enroll_shadow_game,
    load_enrollment_ledger,
    load_shadow_start,
    write_shadow_start,
    write_v1_capture,
)
from analysis_tools.model_v2.evaluate import evaluate_promotion
from analysis_tools.model_v2.postgame import PostgameNormalizationError
from analysis_tools.model_v2.schemas import PostgameArtifact, PregameArtifact

from analysis_tools.model_v2.sources import (
    NaverHttpClient,
    NaverSourceAdapter,
    SourceError,
    SourcePreflight,
    SourceSnapshotCache,
    SourceValidationError,
    write_inventory,
)
from analysis_tools.model_v2.training_data import (
    TeamGameSegmentRow,
    TrainingDataError,
    build_training_rows,
    load_normalized_history,
    load_normalized_source_cache,
    read_reference_training_dataset,
    read_training_dataset,
    write_training_dataset,
)


_MAX_ACCEPTANCE_EXPECTED_LINEAGE_BYTES = 1024 * 1024


EXIT_OK = 0
EXIT_USAGE = 2
EXIT_SOURCE_ERROR = 3
EXIT_NOT_READY = 4


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Cache and preflight KBO model V2 sources.")
    commands = parser.add_subparsers(dest="command", required=True)

    cache = commands.add_parser("cache-sources", help="fill missing public source snapshots")
    _date_arguments(cache)
    cache.add_argument("--cache-root", type=Path, default=Path("cache/model-v2-sources"))

    preflight = commands.add_parser("preflight-sources", help="inventory cached evidence without mutating it")
    _date_arguments(preflight)
    preflight.add_argument("--session", type=Path)
    preflight.add_argument("--primary-cache", type=Path, default=Path("cache"))
    preflight.add_argument("--lineup-root", type=Path)
    preflight.add_argument("--source-cache", type=Path, default=Path("cache/model-v2-sources"))
    preflight.add_argument("--approved-exclusions", type=Path, default=Path("data/audit-inputs/approved-exclusions.json"))
    preflight.add_argument("--output", type=Path, default=Path("/tmp/kbo-v2-source-inventory.json"))

    training = commands.add_parser("build-training-data", help="build canonical immutable training rows")
    _date_arguments(training)
    training.add_argument("--regular-season-only", action="store_true")
    training.add_argument("--source-cache", type=Path, required=True)
    training.add_argument("--output-root", type=Path, required=True)

    reference = commands.add_parser("build-reference-stats", help="freeze training-only reference statistics")
    reference.add_argument("--training-root", type=Path, required=True)
    reference.add_argument("--through-season", type=int, required=True)
    reference.add_argument("--output", type=Path, required=True)
    reference.add_argument("--generated-at", help="aware ISO timestamp; defaults to SOURCE_DATE_EPOCH or builder commit time")
    reference.add_argument("--replace-existing", action="store_true", help="atomically replace a conflicting validated artifact")

    validate = commands.add_parser("validate-reference-stats", help="strictly validate frozen reference statistics")
    validate.add_argument("path", type=Path)
    validate.add_argument("--require-current-builder", action="store_true")
    validate_training = commands.add_parser(
        "validate-training-data", help="deep-validate an untrusted training publication",
    )
    validate_training.add_argument("path", type=Path)
    validate_training.add_argument("--expected-builder-commit")

    calibration_preflight = commands.add_parser(
        "calibration-preflight",
        help="verify calibration coverage and publish an isolated training generation",
    )
    calibration_preflight.add_argument("--config", type=Path)
    calibration_preflight.add_argument("--training-pointer", type=Path, required=True)
    calibration_preflight.add_argument("--source-cache", type=Path, required=True)
    calibration_preflight.add_argument("--frozen-pregame-root", type=Path, required=True)
    calibration_preflight.add_argument("--official-postgame-root", type=Path, required=True)
    calibration_preflight.add_argument("--output-generation-root", type=Path, required=True)
    calibration_preflight.add_argument("--output", type=Path, required=True)

    first_five_fit = commands.add_parser(
        "fit-first-five-calibration",
        help="fit a training-only first-five scoring-share artifact",
    )
    first_five_fit.add_argument("--config", type=Path, required=True)
    first_five_fit.add_argument("--training-pointer", type=Path, required=True)
    first_five_fit.add_argument(
        "--source-training-pointer", type=Path, required=True,
    )
    first_five_fit.add_argument(
        "--frozen-pregame-root", type=Path, required=True,
    )
    first_five_fit.add_argument("--implementation-revision", required=True)
    first_five_fit.add_argument("--seed", type=int, required=True)
    first_five_fit.add_argument("--output", type=Path, required=True)

    handoff_fit = commands.add_parser(
        "fit-handoff-residual",
        help="fit a training-only bullpen handoff residual artifact",
    )
    handoff_fit.add_argument("--config", type=Path, required=True)
    handoff_fit.add_argument("--training-pointer", type=Path, required=True)
    handoff_fit.add_argument("--implementation-revision", required=True)
    handoff_fit.add_argument("--seed", type=int, required=True)
    handoff_fit.add_argument("--output", type=Path, required=True)

    run_conversion_fit = commands.add_parser(
        "fit-run-conversion-support",
        help="fit a training-only run-conversion support artifact",
    )
    run_conversion_fit.add_argument("--config", type=Path, required=True)
    run_conversion_fit.add_argument("--training-pointer", type=Path, required=True)
    run_conversion_fit.add_argument("--implementation-revision", required=True)
    run_conversion_fit.add_argument("--seed", type=int, required=True)
    run_conversion_fit.add_argument("--output", type=Path, required=True)

    repeated_error_replay = commands.add_parser(
        "replay-repeated-error-calibration",
        help="compile immutable baseline or calibration-candidate replay rows",
    )
    repeated_error_replay.add_argument(
        "--variant",
        choices=("baseline", "first-five", "handoff", "run-conversion", "combined"),
        required=True,
    )
    repeated_error_replay.add_argument("--config", type=Path, required=True)
    repeated_error_replay.add_argument("--fitted", type=Path, required=True)
    repeated_error_replay.add_argument(
        "--frozen-pregame-root", type=Path, required=True,
    )
    repeated_error_replay.add_argument("--first-five-artifact", type=Path)
    repeated_error_replay.add_argument("--handoff-artifact", type=Path)
    repeated_error_replay.add_argument("--conversion-artifact", type=Path)
    repeated_error_replay.add_argument("--seed", type=int, required=True)
    repeated_error_replay.add_argument("--output-root", type=Path, required=True)

    repeated_error_evaluate = commands.add_parser(
        "evaluate-repeated-error-calibration",
        help="evaluate paired repeated-error calibration replay roots",
    )
    repeated_error_evaluate.add_argument("--config", type=Path, required=True)
    repeated_error_evaluate.add_argument("--fitted", type=Path, required=True)
    repeated_error_evaluate.add_argument("--baseline-root", type=Path, required=True)
    repeated_error_evaluate.add_argument(
        "--frozen-pregame-root", type=Path, required=True,
    )
    repeated_error_evaluate.add_argument("--first-five-root", type=Path)
    repeated_error_evaluate.add_argument("--handoff-root", type=Path)
    repeated_error_evaluate.add_argument("--run-conversion-root", type=Path)
    repeated_error_evaluate.add_argument("--combined-root", type=Path)
    repeated_error_evaluate.add_argument("--first-five-artifact", type=Path)
    repeated_error_evaluate.add_argument("--handoff-artifact", type=Path)
    repeated_error_evaluate.add_argument("--conversion-artifact", type=Path)
    repeated_error_evaluate.add_argument(
        "--official-postgame-root", type=Path, required=True,
    )
    repeated_error_evaluate.add_argument(
        "--implementation-revision", required=True,
    )
    repeated_error_evaluate.add_argument("--bootstrap-seed", type=int, required=True)
    repeated_error_evaluate.add_argument(
        "--bootstrap-resamples", type=int, required=True,
    )
    repeated_error_evaluate.add_argument("--output", type=Path, required=True)

    manifest = commands.add_parser("build-manifest", help="build the locked audit candidate manifest")
    _date_arguments(manifest)
    manifest.add_argument("--source-cache", type=Path, required=True)
    manifest.add_argument("--expected-count", type=int, default=73)
    manifest.add_argument("--output", type=Path, required=True)

    backfill = commands.add_parser("backfill", help="backfill immutable audit artifacts")
    backfill.add_argument("--config", type=Path, required=True)
    backfill.add_argument("--manifest", type=Path, required=True)
    backfill.add_argument("--session", type=Path, required=True)
    backfill.add_argument("--source-inventory", type=Path, required=True)
    backfill.add_argument("--source-cache", type=Path, required=True)
    backfill.add_argument("--reference-stats", type=Path, required=True)
    backfill.add_argument("--artifact-root", type=Path, required=True)
    backfill.add_argument("--summary-output", type=Path, default=Path("reports/model_v2/backfill-summary.json"))

    report = commands.add_parser("report-audit", help="write audit summary and CSV reports")
    report.add_argument("--summary", type=Path, required=True)
    report.add_argument("--output-root", type=Path, default=Path("reports/model_v2"))
    report.add_argument("--first-five-monitor-build", type=Path)

    first_five_monitor = commands.add_parser(
        "build-first-five-monitor",
        help="build the immutable first-five calibration monitor input",
    )
    first_five_monitor.add_argument("--final-root", type=Path, required=True)
    first_five_monitor.add_argument("--artifact-root", type=Path, required=True)
    first_five_monitor.add_argument("--output", type=Path, required=True)

    validate_audit_parser = commands.add_parser("validate-audit", help="validate audit artifacts and consistency")
    validate_audit_parser.add_argument("--manifest", type=Path, required=True)
    validate_audit_parser.add_argument("--artifact-root", type=Path, required=True)
    validate_audit_parser.add_argument("--expected-count", type=int, default=73)

    thresholds = commands.add_parser("build-thresholds", help="freeze threshold-only market products")
    thresholds.add_argument("--date", required=True)
    thresholds.add_argument("--market-cache", type=Path, required=True)
    thresholds.add_argument("--output", type=Path, required=True)
    thresholds.add_argument("--game-id")
    thresholds.add_argument("--totocan", type=Path)

    project = commands.add_parser("project", help="write a baseball projection and optional market evaluation")
    project.add_argument("--config", type=Path)
    project.add_argument("--pregame", type=Path, required=True)
    project.add_argument("--fitted", type=Path, required=True)
    project.add_argument("--thresholds", type=Path)
    project.add_argument("--identity-registry", type=Path)
    project.add_argument("--context", type=Path)
    project.add_argument("--markdown-output", type=Path)
    project.add_argument("--output", type=Path, required=True)

    slate = commands.add_parser(
        "project-slate", help="compile and project a frozen final KBO slate"
    )
    slate.add_argument("--manifest", type=Path, required=True)
    slate.add_argument("--fitted", type=Path, required=True)
    slate.add_argument("--config", type=Path, required=True)
    slate.add_argument("--repository-root", type=Path, default=Path.cwd())
    slate.add_argument("--v1-root", type=Path)
    slate.add_argument("--shadow-start", type=Path)
    slate.add_argument(
        "--live-artifact-version",
        choices=("v1", "v2"),
        default="v1",
    )
    slate.add_argument("--acceptance-manifest", type=Path)
    slate.add_argument("--approval-manifest", type=Path)
    slate.add_argument("--acceptance-expected-lineage", type=Path)
    slate.add_argument(
        "--mode", choices=("prospective", "replay"), required=True
    )
    slate.add_argument("--output-root", type=Path, required=True)
    slate.add_argument("--report-root", type=Path, required=True)

    fit = commands.add_parser("fit", help="fit a baseball-only V2 artifact")
    fit.add_argument("--config", type=Path, required=True)
    fit.add_argument("--training-root", type=Path, required=True)
    fit.add_argument("--training-through-season", type=int, required=True)
    fit.add_argument("--validation-start", required=True)
    fit.add_argument("--validation-end", required=True)
    fit.add_argument("--shadow-start", type=Path)
    fit.add_argument("--enrollment", type=Path)
    fit.add_argument("--output", type=Path, required=True)

    evaluation = commands.add_parser("evaluate", help="evaluate V2 and eligible V1 fields")
    evaluation.add_argument("--predictions", type=Path, required=True)
    evaluation.add_argument("--postgame", type=Path, required=True)
    evaluation.add_argument("--v1", type=Path, required=True)
    evaluation.add_argument("--enrollment", type=Path, required=True)
    evaluation.add_argument("--first-five-monitor-build", type=Path)
    evaluation.add_argument("--output", type=Path, required=True)

    shadow = commands.add_parser("start-shadow", help="write one immutable shadow epoch anchor")
    shadow.add_argument("--shadow-start", required=True)
    shadow.add_argument("--created-at")
    shadow.add_argument("--implementation-commit")
    shadow.add_argument("--config", type=Path)
    shadow.add_argument("--config-hash")
    shadow.add_argument("--fitted", type=Path)
    shadow.add_argument("--fitted-artifact-revision")
    shadow.add_argument("--parameter-hash")
    shadow.add_argument("--feature-schema-hash")
    shadow.add_argument("--v1-freeze", type=Path)
    shadow.add_argument("--v1-freeze-hash")
    shadow.add_argument("--artifact-store-revision", required=True)
    shadow.add_argument("--output", type=Path, required=True)

    capture = commands.add_parser("capture-v1", help="capture one prospective frozen V1 output")
    capture.add_argument("--shadow-start", type=Path, required=True)
    capture.add_argument("--input", type=Path, required=True)
    capture.add_argument("--output-root", type=Path, required=True)

    enroll = commands.add_parser("enroll-shadow", help="append one validated game to shadow enrollment")
    enroll.add_argument("--shadow-start", type=Path, required=True)
    enroll.add_argument("--v1", type=Path, required=True)
    enroll.add_argument("--v2", type=Path, required=True)
    enroll.add_argument("--ledger", type=Path, required=True)

    attach = commands.add_parser("attach-postgame", help="validate and attach one official postgame artifact")
    attach.add_argument("--pregame", type=Path, required=True)
    attach.add_argument("--postgame", type=Path, required=True)
    attach.add_argument("--output", type=Path, required=True)

    grade = commands.add_parser("grade", help="grade one immutable pregame/postgame pair")
    grade.add_argument("--pregame", type=Path, required=True)
    grade.add_argument("--v1-capture", type=Path)
    grade.add_argument("--v2-projection", type=Path)
    grade.add_argument("--postgame", type=Path, required=True)
    grade.add_argument("--reference-stats", type=Path, required=True)
    grade.add_argument("--config", type=Path, required=True)
    grade.add_argument("--output", type=Path, required=True)

    promotion = commands.add_parser("promotion", help="evaluate prospective shadow promotion gates")
    promotion.add_argument("--enrollment", type=Path, required=True)
    promotion.add_argument("--shadow-start", type=Path)
    promotion.add_argument("--config", type=Path)
    promotion.add_argument("--output", type=Path, required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
        if args.command == "build-thresholds":
            return _build_thresholds(args)
        if args.command == "project":
            return _project(args)
        if args.command == "project-slate":
            return _project_slate(args)
        if args.command == "attach-postgame":
            return _attach_postgame(args)
        if args.command == "grade":
            return _grade(args)
        if args.command == "promotion":
            return _promotion(args)
        if args.command == "fit":
            return _fit(args)
        if args.command == "evaluate":
            return _evaluate(args)
        if args.command == "build-first-five-monitor":
            return _build_first_five_monitor(args)
        if args.command == "start-shadow":
            return _start_shadow(args)
        if args.command == "capture-v1":
            return _capture_v1(args)
        if args.command == "enroll-shadow":
            return _enroll_shadow(args)
        if args.command in {"cache-sources", "preflight-sources", "build-training-data"}:
            start = _iso_date(args.start, "start")
            end = _iso_date(args.end, "end")
            _validate_range(start, end)
            if args.command == "cache-sources":
                return _cache_sources(args, start, end)
            if args.command == "preflight-sources":
                return _preflight_sources(args, start, end)
            return _build_training_data(args, start, end)
        if args.command == "build-reference-stats":
            return _build_reference_stats(args)
        if args.command == "validate-training-data":
            return _validate_training_data(args)
        if args.command == "calibration-preflight":
            return _calibration_preflight(args)
        if args.command == "fit-first-five-calibration":
            return _fit_first_five_calibration(args)
        if args.command == "fit-handoff-residual":
            return _fit_handoff_residual(args)
        if args.command == "fit-run-conversion-support":
            return _fit_run_conversion_support(args)
        if args.command == "replay-repeated-error-calibration":
            return _replay_repeated_error_calibration(args)
        if args.command == "evaluate-repeated-error-calibration":
            return _evaluate_repeated_error_calibration(args)
        if args.command == "build-manifest":
            return _build_manifest(args)
        if args.command == "backfill":
            return _backfill(args)
        if args.command == "report-audit":
            return _report_audit(args)
        if args.command == "validate-audit":
            return _validate_audit(args)
        return _validate_reference_stats(args)
    except SourceValidationError as error:
        print(f"error: {error}", file=sys.stderr)
        return EXIT_USAGE
    except MarketThresholdError as error:
        print(f"error: {error}", file=sys.stderr)
        return EXIT_USAGE
    except ShadowValidationError as error:
        print(f"error: {error}", file=sys.stderr)
        return EXIT_NOT_READY
    except (IdentityError, PostgameNormalizationError) as error:
        print(f"data error: {error}", file=sys.stderr)
        return EXIT_SOURCE_ERROR
    except (LiveSourceError, LiveInputError) as error:
        print(f"data error: {error}", file=sys.stderr)
        return EXIT_SOURCE_ERROR
    except FileExistsError as error:
        print(f"error: {error}", file=sys.stderr)
        return EXIT_NOT_READY
    except SourceError as error:
        print(f"source error: {error}", file=sys.stderr)
        return EXIT_SOURCE_ERROR
    except (BackfillError, TrainingDataError, ReferenceStatsError, OSError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return EXIT_USAGE


def _date_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--start", required=True, help="inclusive ISO date")
    parser.add_argument("--end", required=True, help="inclusive ISO date")


def _iso_date(value: str, label: str) -> date:
    if len(value) != 10:
        raise SourceValidationError(f"{label} must be an ISO date (YYYY-MM-DD)")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as error:
        raise SourceValidationError(f"{label} must be an ISO date (YYYY-MM-DD)") from error
    if parsed.isoformat() != value:
        raise SourceValidationError(f"{label} must be an ISO date (YYYY-MM-DD)")
    return parsed


def _validate_range(start: date, end: date) -> None:
    if start > end:
        raise SourceValidationError("start date must not be after end date")
    if (end - start).days + 1 > 1000:
        raise SourceValidationError("date range must not exceed 1000 days")


def _cache_sources(args: argparse.Namespace, start: date, end: date) -> int:
    if args.cache_root.exists() and not args.cache_root.is_dir():
        raise SourceValidationError(f"cache root is not a directory: {args.cache_root}")
    cache = SourceSnapshotCache(args.cache_root)
    adapter = NaverSourceAdapter(cache, NaverHttpClient())
    snapshots_written = 0
    snapshots_available = 0
    cache_hits = 0
    current = start
    while current <= end:
        result = adapter.cache_date_result(current)
        snapshots_written += result.snapshots_written
        snapshots_available += result.snapshots_available
        cache_hits += result.cache_hits
        current += timedelta(days=1)
    output = {
        "cache_hits": cache_hits,
        "cache_root": str(args.cache_root),
        "end": end.isoformat(),
        "snapshots_available": snapshots_available,
        "snapshots_written": snapshots_written,
        "start": start.isoformat(),
    }
    print(json.dumps(output, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
    return EXIT_OK


def _preflight_sources(args: argparse.Namespace, start: date, end: date) -> int:
    if args.session is None:
        raise SourceValidationError("--session is required for preflight-sources")
    if args.lineup_root is None:
        raise SourceValidationError("--lineup-root is required for preflight-sources")
    _require_file(args.session, "session")
    _require_directory(args.primary_cache, "primary cache")
    _require_directory(args.lineup_root, "lineup root")
    _require_directory(args.source_cache, "source cache")
    _require_file(args.approved_exclusions, "approved exclusions")
    report = SourcePreflight(
        SourceSnapshotCache(args.source_cache),
        primary_cache=args.primary_cache,
        lineup_root=args.lineup_root,
    ).run(
        start=start,
        end=end,
        session_path=args.session,
        approved_exclusions_path=args.approved_exclusions,
    )
    write_inventory(args.output, report)
    summary = {
        "candidate_game_count": report["candidate_game_count"],
        "excluded_game_count": report["excluded_game_count"],
        "output": str(args.output),
        "ready": report["ready"],
    }
    print(json.dumps(summary, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
    return EXIT_OK if report["ready"] else EXIT_NOT_READY


def _build_training_data(args: argparse.Namespace, start: date, end: date) -> int:
    builder_commit = _builder_revision(require_clean=True)
    if args.source_cache.is_file():
        games = load_normalized_history(args.source_cache)
        games = tuple(game for game in games if start <= game.game_date <= end)
    else:
        games = load_normalized_source_cache(args.source_cache, start=start, end=end, regular_season_only=args.regular_season_only)
    dataset = build_training_rows(games, regular_season_only=args.regular_season_only)
    publication = write_training_dataset(dataset, args.output_root, builder_commit=builder_commit)
    print(json.dumps({
        "builder_commit": builder_commit,
        "manifest": str(publication.manifest_path),
        "row_counts": dataset.row_counts,
        "training_hash": dataset.training_hash,
    }, sort_keys=True, separators=(",", ":")))
    return EXIT_OK


def _calibration_preflight(args: argparse.Namespace) -> int:
    if args.config is not None:
        load_config(args.config)
    builder_revision = _calibration_builder_revision(require_clean=True)
    if (
        len(builder_revision) != 40
        or any(character not in "0123456789abcdef" for character in builder_revision)
    ):
        raise ReferenceStatsError("cannot determine committed builder revision")
    report = _run_calibration_preflight(
        training_pointer=args.training_pointer,
        source_cache=args.source_cache,
        frozen_pregame_root=args.frozen_pregame_root,
        official_postgame_root=args.official_postgame_root,
        output_generation_root=args.output_generation_root,
        output=args.output,
        builder_revision=builder_revision,
    )
    print(json.dumps(report, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
    return EXIT_OK if report["status"] == "ready" else EXIT_NOT_READY


def _fit_first_five_calibration(args: argparse.Namespace) -> int:
    revision, revision_created_at = resolve_first_five_calibration_revision(
        args.implementation_revision
    )
    current_revision = first_five_calibration_builder_revision(require_clean=True)
    if revision != current_revision:
        raise FirstFiveCalibrationRevisionError(
            "implementation revision must equal the current first-five calibration builder revision"
        )
    with open_first_five_calibration_output(args.output) as output_target:
        config_bytes = output_target.hold_input_bytes(
            "config", args.config, required=True,
        )
        training_is_current = args.training_pointer.name == "current"
        training_pointer_bytes = output_target.hold_input_bytes(
            "training pointer" if training_is_current else "training manifest",
            args.training_pointer,
            required=True,
        )
        assert config_bytes is not None
        assert training_pointer_bytes is not None
        config = load_config_bytes(config_bytes, source=str(args.config))
        trust = load_first_five_park_trust(
            args.source_training_pointer, args.frozen_pregame_root,
        )
        output_target.hold_trust_snapshot(trust)
        generation = validate_calibration_generation(
            args.training_pointer,
            first_five_park_anchors=trust.park_anchors,
            source_training_pointer=trust.source_pointer,
            current_pointer_bytes=(
                training_pointer_bytes if training_is_current else None
            ),
            manifest_snapshot_bytes=(
                None if training_is_current else training_pointer_bytes
            ),
        )
        manifest = dict(generation.manifest)
        manifest_path = getattr(generation, "manifest_path", None)
        consumed_files = getattr(generation, "consumed_files", None)
        if consumed_files is not None:
            output_target.hold_verified_inputs(
                "calibration generation input", consumed_files,
            )
        else:
            resolved_inputs: list[tuple[str, Path]] = []
            if isinstance(manifest_path, Path):
                resolved_inputs.append(("training manifest", manifest_path))
                file_hashes = manifest.get("file_hashes", {})
                if isinstance(file_hashes, Mapping):
                    resolved_inputs.extend(
                        ("training table", manifest_path.parent / filename)
                        for filename in file_hashes
                        if type(filename) is str
                    )
            output_target.hold_inputs(resolved_inputs)
        row_counts = manifest.get("row_counts", {})
        exclusions = manifest.get("exclusions", {})
        base_summary = {
            "artifact_hash": None,
            "exclusions": exclusions,
            "output": str(args.output),
            "row_counts": row_counts,
        }
        if manifest.get("family_statuses", {}).get("first_five") != "ready":
            report = {
                **base_summary,
                "reason": "calibration_coverage_insufficient",
                "schema_version": "first-five-calibration-fit-report.v1",
                "status": "deferred",
            }
            print(json.dumps(
                report,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ))
            return EXIT_NOT_READY
        rows = tuple(
            row for row in generation.rows if type(row) is FirstFiveTrainingRow
        )
        try:
            artifact = fit_first_five_calibration(
                rows,
                revision=revision,
                seed=args.seed,
            )
        except FirstFiveCalibrationRevisionError:
            raise
        except FirstFiveCalibrationFitError:
            report = {
                **base_summary,
                "reason": "calibration_coverage_insufficient",
                "schema_version": "first-five-calibration-fit-report.v1",
                "status": "deferred",
            }
            print(json.dumps(
                report,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ))
            return EXIT_NOT_READY
        load_first_five_calibration(
            artifact,
            scheduled_first_pitch=revision_created_at,
            max_age_days=config.live.calibration_artifact_max_age_days,
        )
        output_target.write(artifact)
        print(
            json.dumps(
                {
                    **base_summary,
                    "artifact_hash": artifact["sha256"],
                    "status": "ready",
                },
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
        )
        return EXIT_OK


def _fit_handoff_residual(args: argparse.Namespace) -> int:
    with open_handoff_residual_output(args.output) as output_target:
        config_bytes = output_target.hold_input_bytes(
            "config", args.config, required=True,
        )
        training_is_current = args.training_pointer.name == "current"
        pointer_bytes = output_target.hold_input_bytes(
            "training pointer" if training_is_current else "training manifest",
            args.training_pointer,
            required=True,
        )
        assert config_bytes is not None
        assert pointer_bytes is not None
        config = load_config_bytes(config_bytes, source=str(args.config))
        revision, revision_created_at = resolve_first_five_calibration_revision(
            args.implementation_revision
        )
        current_revision = _calibration_builder_revision(require_clean=True)
        if revision != current_revision:
            raise HandoffResidualRevisionError(
                "implementation revision must equal the current calibration builder revision"
            )
        generation = validate_calibration_generation(
            args.training_pointer,
            current_pointer_bytes=pointer_bytes if training_is_current else None,
            manifest_snapshot_bytes=None if training_is_current else pointer_bytes,
        )
        manifest = dict(generation.manifest)
        consumed_files = getattr(generation, "consumed_files", None)
        if consumed_files is not None:
            output_target.hold_verified_inputs(
                "calibration generation input", consumed_files,
            )
        else:
            manifest_path = getattr(generation, "manifest_path", None)
            output_target.hold_inputs(
                [] if not isinstance(manifest_path, Path) else [
                    ("training manifest", manifest_path)
                ]
            )
        base_summary = {
            "artifact_hash": None,
            "exclusions": manifest.get("exclusions", {}),
            "output": str(args.output),
            "row_counts": manifest.get("row_counts", {}),
        }
        if manifest.get("family_statuses", {}).get("handoff") != "ready":
            print(json.dumps(
                {
                    **base_summary,
                    "reason": "handoff_residual_coverage_insufficient",
                    "schema_version": "bullpen-handoff-residual-fit-report.v1",
                    "status": "deferred",
                },
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ))
            return EXIT_NOT_READY
        rows = tuple(
            row for row in generation.rows if type(row) is HandoffTrainingRow
        )
        try:
            artifact = fit_handoff_residual(
                rows,
                revision=revision,
                seed=args.seed,
            )
        except HandoffResidualRevisionError:
            raise
        except HandoffResidualFitError:
            print(json.dumps(
                {
                    **base_summary,
                    "reason": "handoff_residual_coverage_insufficient",
                    "schema_version": "bullpen-handoff-residual-fit-report.v1",
                    "status": "deferred",
                },
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ))
            return EXIT_NOT_READY
        load_handoff_residual(
            artifact,
            scheduled_first_pitch=revision_created_at,
            max_age_days=config.live.calibration_artifact_max_age_days,
        )
        output_target.write(artifact)
        print(json.dumps(
            {
                **base_summary,
                "artifact_hash": artifact["sha256"],
                "schema_version": "bullpen-handoff-residual-fit-report.v1",
                "status": "ready",
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ))
        return EXIT_OK


def _fit_run_conversion_support(args: argparse.Namespace) -> int:
    with open_run_conversion_support_output(args.output) as output_target:
        config_bytes = output_target.hold_input_bytes(
            "config", args.config, required=True,
        )
        training_is_current = args.training_pointer.name == "current"
        pointer_bytes = output_target.hold_input_bytes(
            "training pointer" if training_is_current else "training manifest",
            args.training_pointer,
            required=True,
        )
        assert config_bytes is not None
        assert pointer_bytes is not None
        config = load_config_bytes(config_bytes, source=str(args.config))
        revision, revision_created_at = resolve_first_five_calibration_revision(
            args.implementation_revision
        )
        current_revision = run_conversion_calibration_builder_revision(
            require_clean=True
        )
        if revision != current_revision:
            raise RunConversionSupportRevisionError(
                "implementation revision must equal the current run-conversion calibration builder revision"
            )
        generation = validate_calibration_generation(
            args.training_pointer,
            current_pointer_bytes=pointer_bytes if training_is_current else None,
            manifest_snapshot_bytes=None if training_is_current else pointer_bytes,
        )
        manifest = dict(generation.manifest)
        consumed_files = getattr(generation, "consumed_files", None)
        if consumed_files is not None:
            output_target.hold_verified_inputs(
                "calibration generation input", consumed_files,
            )
        else:
            manifest_path = getattr(generation, "manifest_path", None)
            output_target.hold_inputs(
                [] if not isinstance(manifest_path, Path) else [
                    ("training manifest", manifest_path)
                ]
            )
        base_summary = {
            "artifact_hash": None,
            "exclusions": manifest.get("exclusions", {}),
            "output": str(args.output),
            "row_counts": manifest.get("row_counts", {}),
        }
        if manifest.get("family_statuses", {}).get("run_conversion") != "ready":
            print(json.dumps(
                {
                    **base_summary,
                    "reason": "run_conversion_support_coverage_insufficient",
                    "schema_version": "run-conversion-support-fit-report.v1",
                    "status": "deferred",
                },
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ))
            return EXIT_NOT_READY
        rows = tuple(
            row
            for row in generation.rows
            if type(row) in (ConversionSupportTrainingRow, TeamGameSegmentRow)
            and (
                type(row) is ConversionSupportTrainingRow
                or row.segment_id == "full_game"
            )
        )
        try:
            artifact = fit_run_conversion_support(
                rows,
                revision=revision,
                seed=args.seed,
            )
        except RunConversionSupportRevisionError:
            raise
        except RunConversionSupportFitError:
            print(json.dumps(
                {
                    **base_summary,
                    "reason": "run_conversion_support_coverage_insufficient",
                    "schema_version": "run-conversion-support-fit-report.v1",
                    "status": "deferred",
                },
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ))
            return EXIT_NOT_READY
        load_run_conversion_support(
            artifact,
            scheduled_first_pitch=revision_created_at,
            max_age_days=config.live.calibration_artifact_max_age_days,
        )
        output_target.write(artifact)
        print(json.dumps(
            {
                **base_summary,
                "artifact_hash": artifact["sha256"],
                "schema_version": "run-conversion-support-fit-report.v1",
                "status": "ready",
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ))
        return EXIT_OK


def _replay_repeated_error_calibration(args: argparse.Namespace) -> int:
    active_artifacts = {
        "first_five": args.first_five_artifact,
        "handoff": args.handoff_artifact,
        "run_conversion": args.conversion_artifact,
    }
    expected = {
        "baseline": frozenset(),
        "first-five": frozenset({"first_five"}),
        "handoff": frozenset({"handoff"}),
        "run-conversion": frozenset({"run_conversion"}),
        "combined": frozenset(active_artifacts),
    }[args.variant]
    supplied = frozenset(
        name for name, path in active_artifacts.items() if path is not None
    )
    if supplied != expected:
        raise ValueError(
            "replay artifact arguments must exactly match the selected variant"
        )
    report = compile_repeated_error_replay(
        variant=args.variant,
        config=args.config,
        fitted=args.fitted,
        frozen_pregame_root=args.frozen_pregame_root,
        active_artifacts=active_artifacts,
        seed=args.seed,
        output_root=args.output_root,
    )
    print(json.dumps(report, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
    return EXIT_OK


def _evaluate_repeated_error_calibration(args: argparse.Namespace) -> int:
    report = evaluate_repeated_error_replay_roots(
        config=args.config,
        fitted=args.fitted,
        baseline_root=args.baseline_root,
        candidate_roots={
            "first_five": args.first_five_root,
            "handoff": args.handoff_root,
            "run_conversion": args.run_conversion_root,
            "combined": args.combined_root,
        },
        active_artifacts={
            "first_five": args.first_five_artifact,
            "handoff": args.handoff_artifact,
            "run_conversion": args.conversion_artifact,
        },
        frozen_pregame_root=args.frozen_pregame_root,
        official_postgame_root=args.official_postgame_root,
        implementation_revision=args.implementation_revision,
        bootstrap_seed=args.bootstrap_seed,
        bootstrap_resamples=args.bootstrap_resamples,
        output=args.output,
    )
    print(json.dumps(report, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
    return EXIT_OK


def _build_manifest(args: argparse.Namespace) -> int:
    start = _iso_date(args.start, "start")
    end = _iso_date(args.end, "end")
    _validate_range(start, end)
    games = build_manifest(
        args.source_cache,
        start=start,
        end=end,
        expected_count=args.expected_count,
        output=args.output,
    )
    print(json.dumps({"candidate_games": len(games), "output": str(args.output)}, sort_keys=True, separators=(",", ":")))
    return EXIT_OK


def _backfill(args: argparse.Namespace) -> int:
    if args.session is not None:
        _require_file(args.session, "session")
    _require_file(args.source_inventory, "source inventory")
    if args.source_cache is not None:
        _require_directory(args.source_cache, "source cache")
    summary = backfill_audit(
        args.config,
        args.manifest,
        source_inventory=args.source_inventory,
        reference_stats=args.reference_stats,
        artifact_root=args.artifact_root,
        session=args.session,
        source_cache=args.source_cache,
    )
    args.summary_output.parent.mkdir(parents=True, exist_ok=True)
    args.summary_output.write_text(
        json.dumps(summary.to_dict(), ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(summary.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":")))
    return EXIT_OK


def _report_audit(args: argparse.Namespace) -> int:
    try:
        summary = json.loads(args.summary.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise BackfillError(f"cannot read backfill summary: {args.summary}") from error
    monitor_build = (
        load_first_five_monitor_build(args.first_five_monitor_build)
        if args.first_five_monitor_build is not None
        else None
    )
    paths = write_audit_reports(
        summary,
        args.output_root,
        first_five_monitor_rows=monitor_build,
    )
    print(json.dumps({"summary": str(paths.summary_json), "games": str(paths.games_csv)}, sort_keys=True, separators=(",", ":")))
    return EXIT_OK


def _build_first_five_monitor(args: argparse.Namespace) -> int:
    build = validate_first_five_monitor_build(
        build_first_five_monitor_rows(args.final_root, args.artifact_root)
    )
    write_inventory(args.output, build)
    print(
        json.dumps(
            {
                "candidate_n": build["candidate_n"],
                "eligible_n": build["eligible_n"],
                "excluded_n": build["excluded_n"],
                "output": str(args.output),
            },
            sort_keys=True,
            separators=(",", ":"),
        )
    )
    return EXIT_OK


def _validate_audit(args: argparse.Namespace) -> int:
    errors = validate_audit(
        args.manifest,
        args.artifact_root,
        expected_count=args.expected_count,
    )
    if errors:
        for error in errors:
            print(error, file=sys.stderr)
        return EXIT_NOT_READY
    print(json.dumps({"candidate_games": args.expected_count, "valid": True}, sort_keys=True, separators=(",", ":")))
    return EXIT_OK


def _build_thresholds(args: argparse.Namespace) -> int:
    try:
        market_snapshot = json.loads(args.market_cache.read_text(encoding="utf-8"))
        manual = json.loads(args.totocan.read_text(encoding="utf-8")) if args.totocan else None
    except (OSError, json.JSONDecodeError) as error:
        raise MarketThresholdError(f"cannot read market threshold input: {error}") from error
    payload = build_threshold_snapshot(
        market_snapshot,
        game_id=args.game_id,
        manual_totocan=manual,
    )
    path = write_threshold_snapshot(args.output, payload)
    print(json.dumps({"game_id": payload["game_id"], "output": str(path), "thresholds": payload["thresholds"]}, sort_keys=True, separators=(",", ":")))
    return EXIT_OK


def _project(args: argparse.Namespace) -> int:
    try:
        pregame = json.loads(args.pregame.read_text(encoding="utf-8"))
        fitted = json.loads(args.fitted.read_text(encoding="utf-8"))
        thresholds = load_threshold_snapshot(args.thresholds) if args.thresholds else None
    except (OSError, json.JSONDecodeError) as error:
        raise MarketThresholdError(f"cannot read projection input: {error}") from error
    _validate_pregame_time(pregame)
    priority_policy = None
    if args.config is not None and not args.config.is_file():
        raise MarketThresholdError(f"config file does not exist: {args.config}")
    if args.config is not None:
        loaded_config = load_config(args.config)
        config = loaded_config.simulation.model_dump()
        priority_policy = loaded_config.market.side_priority.model_dump()
        pregame = dict(pregame)
        existing_config = pregame.get("config")
        if isinstance(existing_config, dict):
            pregame["config"] = {**config, **existing_config}
        else:
            pregame["config"] = config
    identity_lock = _identity_lock(pregame, args.identity_registry)
    context = _load_context(pregame, args.context)
    projection_input = dict(pregame)
    baseball_input = dict(projection_input.get("baseball_input", {}))
    projection_context = context["projection"]
    baseball_context = dict(baseball_input.get("context", {}))
    baseball_context.update({
        "traffic_multiplier": projection_context["traffic_multiplier"],
        "damage_multiplier": round(
            projection_context["xbh_multiplier"] * projection_context["hr_multiplier"], 8
        ),
        "uncertainty": projection_context["uncertainty"],
    })
    baseball_input["context"] = baseball_context
    projection_input["baseball_input"] = baseball_input
    priority_context = pregame.get("priority_context")
    projection = run_projection(
        projection_input,
        fitted,
        thresholds,
        priority_policy=priority_policy,
        priority_context=priority_context if isinstance(priority_context, dict) else None,
    )
    result = projection.to_dict()
    result["context_projection"] = context["projection"]
    if identity_lock is not None:
        result["identity_lock"] = identity_lock
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_bytes(
        (json.dumps(result, ensure_ascii=False, sort_keys=False, indent=2) + "\n").encode("utf-8")
    )
    if args.markdown_output is not None:
        args.markdown_output.parent.mkdir(parents=True, exist_ok=True)
        args.markdown_output.write_text(
            _render_korean_markdown(pregame, result), encoding="utf-8"
        )
    print(json.dumps({
        "baseball_input_hash": projection.baseball_input_hash,
        "draw_hash": projection.draw_hash,
        "market_status": projection.market_evaluation["status"],
        "output": str(args.output),
    }, sort_keys=True, separators=(",", ":")))
    return EXIT_OK


def _project_slate(args: argparse.Namespace) -> int:
    live_artifact_version = getattr(args, "live_artifact_version", "v1")
    acceptance_manifest = getattr(args, "acceptance_manifest", None)
    approval_manifest = getattr(args, "approval_manifest", None)
    expected_lineage = _read_acceptance_expected_lineage(
        getattr(args, "acceptance_expected_lineage", None)
    )
    validate_live_artifact_request(
        live_artifact_version=live_artifact_version,
        acceptance_manifest_path=acceptance_manifest,
        approval_manifest_path=approval_manifest,
        acceptance_expected_lineage=expected_lineage,
    )
    calibration_max_age_days = None
    if live_artifact_version == "v2":
        calibration_max_age_days = load_config(
            args.config
        ).live.calibration_artifact_max_age_days
    with PinnedReportRoot(args.report_root) as report_store:
        result = project_live_slate(
            manifest_path=args.manifest,
            fitted_path=args.fitted,
            config_path=args.config,
            repository_root=args.repository_root,
            mode=args.mode,
            output_root=args.output_root,
            report_root=args.report_root,
            v1_root=args.v1_root,
            shadow_start_path=args.shadow_start,
            live_artifact_version=live_artifact_version,
            acceptance_manifest_path=acceptance_manifest,
            approval_manifest_path=approval_manifest,
            acceptance_expected_lineage=expected_lineage,
        )
        report_store.verify()
        reports = write_live_reports(
            result,
            args.report_root,
            pinned_root=report_store,
            reporting_manifest_path=args.manifest,
            reporting_repository_root=args.repository_root,
            reporting_config_path=args.config,
            expected_calibration_lineage=expected_lineage,
            calibration_max_age_days=calibration_max_age_days,
        )
    summary = {
        "schema_version": result["schema_version"],
        "game_date": result["game_date"],
        "mode": result["mode"],
        "counts": result["counts"],
        "shadow": result["shadow"],
        "slate_path": result["slate_path"],
        **reports,
    }
    print(
        json.dumps(
            summary,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    )
    return EXIT_OK


def _read_acceptance_expected_lineage(path: Path | None) -> dict[str, Any] | None:
    if path is None:
        return None
    raw = _read_pinned_bounded_regular_file(
        path,
        "acceptance expected lineage",
        max_bytes=_MAX_ACCEPTANCE_EXPECTED_LINEAGE_BYTES,
    )

    def unique_object(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError(
                    f"acceptance expected lineage contains duplicate key: {key}"
                )
            value[key] = item
        return value

    def reject_constant(value):
        raise ValueError(
            f"acceptance expected lineage contains nonfinite value: {value}"
        )

    try:
        value = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=unique_object,
            parse_constant=reject_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as error:
        raise ValueError("acceptance expected lineage is invalid JSON") from error
    if type(value) is not dict:
        raise ValueError("acceptance expected lineage must contain a JSON object")
    return value


def _identity_lock(pregame: dict[str, Any], registry_path: Path | None) -> dict[str, Any] | None:
    lock = pregame.get("identity_lock")
    if registry_path is None:
        return lock if isinstance(lock, dict) else None
    if not isinstance(lock, dict):
        raise IdentityError(f"game {pregame.get('game_id')}: identity_lock is missing; provide locked schedule and starters")
    registry = IdentityRegistry.from_path(registry_path)
    game_id = str(pregame.get("game_id", ""))
    try:
        game = registry.validate_game(
            game_id,
            date.fromisoformat(str(lock["game_date"])),
            str(lock["home_team_id"]),
            str(lock["away_team_id"]),
        )
        resolved = {}
        for side in ("home", "away"):
            starter = lock[f"{side}_starter"]
            stable_id = registry.resolve_starter(
                str(starter["name"]),
                str(starter["team_id"]),
                team_id=str(starter["team_id"]),
                role="pitcher",
            )
            if stable_id != starter.get("player_id"):
                raise IdentityError(f"game {game_id}: {side}_starter.player_id conflicts with registry; refresh the identity lock")
            resolved[side] = stable_id
    except (KeyError, ValueError) as error:
        raise IdentityError(f"game {game_id}: identity lock is invalid; correct the schedule or starter source") from error
    return {
        "game_id": game.game_id,
        "game_date": game.game_date.isoformat(),
        "home_team_id": game.home_team_id,
        "away_team_id": game.away_team_id,
        "starters": resolved,
    }


def _validate_pregame_time(pregame: dict[str, Any]) -> None:
    if "immutable" in pregame and pregame.get("immutable") is not True:
        raise ShadowValidationError(
            f"game {pregame.get('game_id')}: pregame snapshot is not immutable; freeze it before projection"
        )
    if "phase" in pregame and str(pregame.get("phase")).upper() != "FINAL":
        raise ShadowValidationError(
            f"game {pregame.get('game_id')}: only FINAL pregame snapshots may be projected"
        )
    if "scheduled_first_pitch" not in pregame or "generated_at" not in pregame:
        return
    try:
        first_pitch = datetime.fromisoformat(str(pregame["scheduled_first_pitch"]))
        generated_at = datetime.fromisoformat(str(pregame["generated_at"]))
    except ValueError as error:
        raise ShadowValidationError(
            f"game {pregame.get('game_id')}: pregame timestamps are invalid; use aware KST ISO timestamps"
        ) from error
    if generated_at >= first_pitch:
        raise ShadowValidationError(
            f"game {pregame.get('game_id')}: generated_at is not before first pitch; use a causal pregame snapshot"
        )


def _load_context(pregame: dict[str, Any], path: Path | None) -> dict[str, Any]:
    if path is None:
        raw = {
            "venue_id": str(pregame.get("park_weather", {}).get("park", "unknown")),
            "first_pitch": pregame.get(
                "scheduled_first_pitch", "2000-01-01T00:00:00+09:00"
            ),
        }
    else:
        raw = _read_json_object(path, "context snapshot")
    projection = project_game_context(raw, base_confidence=0.92)
    return {"projection": projection.to_dict()}


def _pregame_for_grading(
    value: dict[str, Any],
    v1_capture: dict[str, Any] | None = None,
    v2_projection: dict[str, Any] | None = None,
) -> PregameArtifact:
    lock = value.get("identity_lock") or {}
    first_pitch = datetime.fromisoformat(value["scheduled_first_pitch"])
    generated_at = datetime.fromisoformat(value["generated_at"])
    home_id = str(lock["home_team_id"])
    away_id = str(lock["away_team_id"])
    claims = value.get("features", {}).get("audit_claims", {})
    market_thresholds, market_selections = _grading_market_contract(
        v1_capture or {}, v2_projection or {}
    )
    features = dict(claims) if isinstance(claims, dict) else {}
    if market_selections:
        features["selection_source_model"] = "V1"
    return PregameArtifact.model_validate({
        "schema_version": "2.0",
        "model_version": value["model_version"],
        "game_id": value["game_id"],
        "scheduled_first_pitch": first_pitch,
        "generated_at": generated_at,
        "phase": "FINAL",
        "immutable": True,
        "home_team": {"team_id": home_id, "name": value.get("matchup", {}).get("home_team", home_id)},
        "away_team": {"team_id": away_id, "name": value.get("matchup", {}).get("away_team", away_id)},
        "home_starter": {"player_id": lock["home_starter"]["player_id"], "team_id": home_id, "name": lock["home_starter"]["name"]},
        "away_starter": {"player_id": lock["away_starter"]["player_id"], "team_id": away_id, "name": lock["away_starter"]["name"]},
        "lineups": value.get("lineups", {}),
        "bullpen": value.get("bullpen", {}),
        "park_weather": value.get("park_weather", {}),
        "market_thresholds": market_thresholds or None,
        "market_selections": market_selections,
        "source_snapshots": [{
            "source_name": "pregame-local",
            "sha256": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "captured_at": generated_at,
        }],
        "features": features,
        "prediction_intervals": {
            "home_runs": {"lower": 0.0, "median": 3.0, "upper": 8.0, "coverage": 0.7},
            "away_runs": {"lower": 0.0, "median": 2.0, "upper": 8.0, "coverage": 0.7},
            "total_runs": {"lower": 1.0, "median": 5.0, "upper": 13.0, "coverage": 0.7},
        },
        "segment_predictions": [
            {"segment": "FIRST_FIVE", "expected_home_runs": 2.0, "expected_away_runs": 2.0, "home_win_probability": 0.5},
            {"segment": "FULL_GAME", "expected_home_runs": 3.0, "expected_away_runs": 2.0, "home_win_probability": 0.55},
        ],
        "data_quality_flags": [],
        "baseball_input_hash": "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
    })


def _grading_market_contract(
    v1_capture: dict[str, Any], v2_projection: dict[str, Any]
):
    categorical = v1_capture.get("categorical", {})
    market = v2_projection.get("market_evaluation", {})
    if not isinstance(categorical, dict) or not isinstance(market, dict):
        return {}, []
    snapshot = market.get("threshold_snapshot", {})
    totals = categorical.get("totals", {})
    if not isinstance(snapshot, dict) or not isinstance(totals, dict):
        return {}, []

    thresholds = {}
    selections = []
    products = {
        "full_game": ("full_game_total", "full_total"),
        "first_five": ("first_five_total", "first_five_total"),
    }
    for segment, (product, kind) in products.items():
        line = snapshot.get(product)
        direction = totals.get(segment)
        if (
            type(line) not in (int, float)
            or direction not in {"under", "over"}
        ):
            continue
        thresholds[product] = line
        selections.append(
            {"kind": kind, "value": line, "direction": direction}
        )
    return thresholds, selections


def _write_immutable_json(path: Path, value: Any) -> None:
    encoded = (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.read_bytes() != encoded:
        raise FileExistsError(f"immutable artifact already contains different content: {path}")
    if not path.exists():
        path.write_bytes(encoded)


def _attach_postgame(args: argparse.Namespace) -> int:
    pregame = _read_json_object(args.pregame, "pregame artifact")
    postgame = _load_postgame_artifact(args.postgame)
    if postgame.game_id != pregame.get("game_id"):
        raise IdentityError(f"game {pregame.get('game_id')}: postgame game_id does not match; select the official result for this game")
    _write_immutable_json(args.output, postgame.model_dump(mode="json"))
    print(json.dumps({"game_id": postgame.game_id, "output": str(args.output), "official_status": postgame.official_status.value}, sort_keys=True, separators=(",", ":")))
    return EXIT_OK


def _grade(args: argparse.Namespace) -> int:
    if (args.v1_capture is None) != (args.v2_projection is None):
        raise ShadowValidationError(
            "grade requires both --v1-capture and --v2-projection"
        )
    raw_pregame = _read_json_object(args.pregame, "pregame artifact")
    v1_capture = (
        _read_json_object(args.v1_capture, "V1 capture")
        if args.v1_capture is not None
        else None
    )
    v2_projection = (
        _read_json_object(args.v2_projection, "V2 projection")
        if args.v2_projection is not None
        else None
    )
    game_id = raw_pregame.get("game_id")
    for label, artifact in (
        ("V1 capture", v1_capture),
        ("V2 projection", v2_projection),
    ):
        if artifact is not None and artifact.get("game_id") != game_id:
            raise IdentityError(
                f"game {game_id}: {label} game_id does not match"
            )
    pregame = _pregame_for_grading(
        raw_pregame,
        v1_capture=v1_capture,
        v2_projection=v2_projection,
    )
    postgame = _load_postgame_artifact(args.postgame)
    reference = validate_reference_statistics(args.reference_stats)
    config = load_config(args.config)
    artifact = grade_game(pregame, postgame, reference, config)
    _write_immutable_json(args.output, artifact.model_dump(mode="json"))
    print(json.dumps({"game_id": artifact.game_id, "output": str(args.output), "script_grade": artifact.script_grade.value}, sort_keys=True, separators=(",", ":")))
    return EXIT_OK


def _promotion(args: argparse.Namespace) -> int:
    config = load_config(args.config) if args.config else None
    epoch = load_shadow_start(args.shadow_start) if args.shadow_start else None
    ledger = load_enrollment_ledger(args.enrollment)
    kwargs = {}
    if config is not None:
        promotion = config.promotion
        kwargs = {
            "block_size": promotion.shadow_block_size,
            "minimum_shadow_games": promotion.minimum_shadow_games,
            "minimum_completed_blocks": promotion.minimum_completed_blocks,
            "aggregate_c_rate_improvement_percentage_points": promotion.aggregate_c_rate_improvement_percentage_points,
            "minimum_improved_first_three_blocks": promotion.minimum_improved_first_three_blocks,
            "maximum_block_regression_percentage_points": promotion.maximum_block_regression_percentage_points,
            "sensitivity_minimum_represented_games": promotion.sensitivity.minimum_represented_games,
            "sensitivity_minimum_remaining_games": promotion.sensitivity.minimum_remaining_games,
            "sensitivity_c_rate_margin_percentage_points": promotion.sensitivity.c_rate_margin_percentage_points,
        }
    report = evaluate_promotion(ledger, shadow_start=epoch, **kwargs)
    serialized = _jsonable(report)
    _write_immutable_json(args.output, serialized)
    print(json.dumps({"decision": report["decision"], "output": str(args.output)}, sort_keys=True, separators=(",", ":")))
    evidence_reasons = {
        reason
        for row in report.get("rejected", [])
        for reason in row.get("reasons", [])
    }
    if evidence_reasons & {
        "leakage", "odds_isolation_failure", "identity_conflict",
        "immutable_snapshot_failure", "snapshot_mismatch",
    }:
        return EXIT_NOT_READY
    return EXIT_OK


def _load_postgame_artifact(path: Path) -> PostgameArtifact:
    try:
        return PostgameArtifact.model_validate_json(path.read_bytes())
    except (OSError, ValueError) as error:
        raise PostgameNormalizationError(
            f"postgame {path}: official artifact is invalid; normalize the official hashed result and retry"
        ) from error


def _jsonable(value: Any) -> Any:
    if hasattr(value, "to_dict") and callable(value.to_dict):
        return _jsonable(value.to_dict())
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return value


def _render_korean_markdown(pregame: dict[str, Any], result: dict[str, Any]) -> str:
    projection = result["baseball_projection"]
    market = result["market_evaluation"]
    starters = pregame.get("starters", {})
    lines = [
        f"# {pregame.get('matchup', {}).get('away_team', pregame.get('away_team', {}).get('name', '원정'))} vs {pregame.get('matchup', {}).get('home_team', pregame.get('home_team', {}).get('name', '홈'))}",
        "",
        "## 매치업",
        f"- 경기 ID: `{pregame.get('game_id')}`",
        f"- 시작 시각: {pregame.get('scheduled_first_pitch')}",
        "",
        "## 선발 투수",
    ]
    for side, label in (("away", "원정"), ("home", "홈")):
        starter = starters.get(side, {})
        lines.append(f"- {label}: {starter.get('name', '미정')} ({starter.get('handedness', '미상')})")
        lines.append(f"  - 구종 구성: {', '.join(f'{pitch} {share:.0%}' for pitch, share in starter.get('pitch_mix', {}).items())}")
        lines.append(f"  - 구종별 수치: {_format_pitch_values(starter.get('pitch_values', {}))}")
    lines.extend(("", "## 타구 반응과 타격 사이클"))
    for side, label in (("away", "원정"), ("home", "홈")):
        lineup = pregame.get("lineups", {}).get(side, [])
        lines.append(f"- {label}: " + "; ".join(
            f"{row.get('name', '타자')} pitch AVG {row.get('pitch_avg', '미상')}, velocity AVG {row.get('velocity_avg', '미상')} ({row.get('cycle', '기록 없음')})"
            for row in lineup
        ))
    lines.extend(("", "## 불펜", f"- 홈: {pregame.get('bullpen', {}).get('home', {})}", f"- 원정: {pregame.get('bullpen', {}).get('away', {})}"))
    lines.extend(("", "## 수비와 포수", f"- {pregame.get('defense_catcher', {})}"))
    lines.extend(("", "## 구장과 날씨", f"- {pregame.get('park_weather', {})}"))
    lines.extend(("", "## 상품 표", f"- 상태: {market.get('status')}", f"- 상품: {market.get('products', {}) or '기준선 없음'}"))
    lines.extend(("", "## 점수 분포", f"- 전반 5이닝: {projection.get('score_summary', {}).get('first_five_total', {})}", f"- 전체 경기: {projection.get('score_summary', {}).get('full_game_total', {})}"))
    lines.extend(("", "## 우선순위", f"- {market.get('priorities') or '기준선이 없어 우선순위를 제시하지 않음'}"))
    return "\n".join(lines) + "\n"


def _format_pitch_values(values: Any) -> str:
    if not isinstance(values, dict):
        return "기록 없음"
    return ", ".join(
        f"{pitch}: AVG {data.get('avg', '미상')}, 구속 AVG {data.get('velocity_avg', '미상')}"
        for pitch, data in values.items() if isinstance(data, dict)
    ) or "기록 없음"


def _fit(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    published_dataset = None
    if args.training_root.is_dir() and (args.training_root / "CURRENT").is_file():
        published_dataset = read_training_dataset(args.training_root)
        rows = published_dataset.all_rows
    else:
        rows = load_training_rows(_training_rows_path(args.training_root))
    training_end = date(args.training_through_season, 12, 31)
    validation_start = _iso_date(args.validation_start, "validation-start")
    validation_end = _iso_date(args.validation_end, "validation-end")
    if validation_start > validation_end:
        raise TrainingDataError("validation-start must not be after validation-end")
    if validation_start <= training_end:
        raise TrainingDataError("validation window must start after training window")
    quarantined_quality = "quarantined_ambiguous_relay_timing"
    training_candidates = tuple(row for row in rows if row.game_date <= training_end)
    validation_candidates = tuple(
        row for row in rows if validation_start <= row.game_date <= validation_end
    )
    training_rows = tuple(
        row for row in training_candidates
        if row.label_availability_quality != quarantined_quality
    )
    validation_rows = tuple(
        row for row in validation_candidates
        if row.label_availability_quality != quarantined_quality
    )
    if not training_rows:
        raise TrainingDataError("training root contains no rows through the requested season")
    if not validation_rows:
        raise TrainingDataError("training root contains no rows in the requested validation window")
    training_input = (
        published_dataset.with_rows(training_rows)
        if published_dataset is not None
        else training_rows
    )
    now = datetime.now(timezone(timedelta(hours=9)))
    shadow_start = load_shadow_start(args.shadow_start) if args.shadow_start else None
    enrollment = load_enrollment_ledger(args.enrollment) if args.enrollment else ()
    artifact = fit_model(
        training_input,
        known_source_hashes={source_hash for row in training_rows for source_hash in row.source_hashes},
        fitted_at=now,
        generated_at=now,
        seed=config.simulation.seed,
        shadow_start=shadow_start,
        enrollment_ledger=enrollment,
    )
    metrics = dict(artifact.metrics)
    provenance = dict(metrics.get("provenance", {}))
    provenance["validation_date_range"] = {
        "start": validation_start.isoformat(),
        "end": validation_end.isoformat(),
    }
    provenance["validation_row_count"] = len(validation_rows)
    provenance["validation_game_count"] = len({row.game_id for row in validation_rows})
    provenance["quarantined_row_count"] = sum(
        row.label_availability_quality == quarantined_quality for row in rows
    )
    provenance["quarantined_training_row_count"] = len(training_candidates) - len(training_rows)
    provenance["quarantined_validation_row_count"] = len(validation_candidates) - len(validation_rows)
    metrics["provenance"] = provenance
    artifact = artifact.model_copy(update={"metrics": metrics})
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_bytes(serialize_fitted_artifact(artifact))
    print(json.dumps({
        "output": str(args.output),
        "training_start": artifact.training_started_at.isoformat(),
        "training_end": artifact.training_ended_at.isoformat(),
        "validation_start": validation_start.isoformat(),
        "validation_end": validation_end.isoformat(),
        "training_data_hash": artifact.training_data_hash,
        "source_hashes": list(artifact.source_hashes),
        "shadow_start": shadow_start["shadow_start"] if shadow_start else None,
    }, sort_keys=True, separators=(",", ":")))
    return EXIT_OK


def _start_shadow(args: argparse.Namespace) -> int:
    now = datetime.now(timezone(timedelta(hours=9)))
    fitted = _read_json_object(args.fitted, "fitted artifact") if args.fitted else {}
    config_hash = args.config_hash or _file_hash(args.config, "config")
    fitted_revision = args.fitted_artifact_revision or (
        fitted.get("artifact_revision") or _json_hash(fitted, "fitted artifact")
    )
    parameter_hash = args.parameter_hash or fitted.get("parameter_hash")
    feature_schema_hash = args.feature_schema_hash or fitted.get("feature_schema_hash")
    implementation_commit = args.implementation_commit or (
        fitted.get("implementation_commit")
        or fitted.get("metrics", {}).get("provenance", {}).get("git_commit")
    )
    v1_freeze_hash = args.v1_freeze_hash or _freeze_hash(args.v1_freeze)
    payload = {
        "schema_version": "shadow-start.v1",
        "shadow_start": args.shadow_start,
        "created_at": args.created_at or now.isoformat(),
        "implementation_commit": implementation_commit,
        "config_hash": config_hash,
        "feature_schema_hash": feature_schema_hash,
        "fitted_artifact_revision": fitted_revision,
        "parameter_hash": parameter_hash,
        "v1_freeze_hash": v1_freeze_hash,
        "artifact_store_revision": args.artifact_store_revision,
    }
    write_shadow_start(args.output, payload)
    print(json.dumps({"output": str(args.output), "shadow_start": args.shadow_start}, sort_keys=True, separators=(",", ":")))
    return EXIT_OK


def _capture_v1(args: argparse.Namespace) -> int:
    source = _read_json_object(args.input, "V1 input")
    shadow_start = load_shadow_start(args.shadow_start)
    artifact = capture_v1_artifact(source, shadow_start)
    output = args.output_root / datetime.fromisoformat(artifact["scheduled_first_pitch"]).date().isoformat() / f"{artifact['game_id']}.json"
    write_v1_capture(output, artifact)
    print(json.dumps({"game_id": artifact["game_id"], "output": str(output), "artifact_hash": artifact["artifact_hash"]}, sort_keys=True, separators=(",", ":")))
    return EXIT_OK


def _enroll_shadow(args: argparse.Namespace) -> int:
    shadow_start = load_shadow_start(args.shadow_start)
    v1 = _read_json_object(args.v1, "V1 artifact")
    v2 = _read_json_object(args.v2, "V2 artifact")
    record = enroll_shadow_game(v1, v2, shadow_start, args.ledger)
    print(json.dumps({"game_id": record["game_id"], "ledger": str(args.ledger), "stored_at": record["stored_at"]}, sort_keys=True, separators=(",", ":")))
    return EXIT_OK


def _evaluate(args: argparse.Namespace) -> int:
    _load_evaluation_input(args.enrollment)
    games = _merge_evaluation_inputs(args.predictions, args.postgame, args.v1)
    monitor_build = (
        load_first_five_monitor_build(args.first_five_monitor_build)
        if args.first_five_monitor_build is not None
        else ()
    )
    report = evaluate_games(games, first_five_monitor_rows=monitor_build)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps({
        "candidate_n": report["denominators"]["candidate_n"],
        "scored_n": report["denominators"]["scored_n"],
        "excluded_n": report["denominators"]["excluded_n"],
        "output": str(args.output),
    }, sort_keys=True, separators=(",", ":")))
    return EXIT_OK


def _training_rows_path(root: Path) -> Path:
    if root.is_file():
        return root
    if root.is_dir():
        candidates = sorted(root.rglob("*.jsonl"))
        if candidates:
            return candidates[0]
    raise TrainingDataError(f"training root does not contain a JSONL dataset: {root}")


def _merge_evaluation_inputs(*paths: Path) -> list[dict[str, Any]]:
    loaded = [_load_evaluation_input(path) for path in paths]
    same_ids = loaded[0] and all(
        len(values) == len(loaded[0])
        and [item.get("game_id") for item in values] == [item.get("game_id") for item in loaded[0]]
        for values in loaded[1:]
    )
    if same_ids:
        return [
            _merge_record(values)
            for values in zip(*loaded)
        ]
    by_id: dict[str, dict[str, Any]] = {}
    for values in loaded:
        for value in values:
            game_id = str(value.get("game_id", len(by_id)))
            by_id.setdefault(game_id, {}).update(value)
    return list(by_id.values())


def _load_evaluation_input(path: Path) -> list[dict[str, Any]]:
    if path.is_dir():
        values: list[dict[str, Any]] = []
        for candidate in sorted(path.rglob("*.jsonl")):
            values.extend(load_evaluation_games(candidate))
        for candidate in sorted(path.rglob("*.json")):
            values.extend(_load_evaluation_input(candidate))
        return values
    if path.suffix == ".jsonl":
        return load_evaluation_games(path)
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise TrainingDataError(f"cannot read evaluation input: {path}") from error
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    if isinstance(value, dict) and isinstance(value.get("games"), list):
        return [item for item in value["games"] if isinstance(item, dict)]
    if isinstance(value, dict):
        return [value]
    raise TrainingDataError(f"evaluation input must contain objects: {path}")


def _merge_record(values: tuple[dict[str, Any], ...]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for value in values:
        for key, item in value.items():
            if isinstance(item, dict) and isinstance(result.get(key), dict):
                result[key] = {**result[key], **item}
            else:
                result[key] = item
    return result


def _build_reference_stats(args: argparse.Namespace) -> int:
    if args.through_season != 2025:
        raise ReferenceStatsError("through-season must be exactly 2025 for reference-stats-v1")
    builder_commit = _builder_revision(require_clean=True)
    committed_at, tree_hash, blob_hashes = _builder_identity(builder_commit)
    _run_constrained_training_validation(
        args.training_root, expected_builder_commit=builder_commit,
    )
    training = read_reference_training_dataset(
        args.training_root,
        through_season=args.through_season,
        expected_builder_commit=builder_commit,
    )
    generated_at, generation_time_source, generation_time_value = _generation_timestamp(
        args.generated_at, committed_at,
    )
    artifact = build_reference_statistics(
        training,
        builder_commit=training.builder_commit,
        generated_at=generated_at,
        builder_committed_at=committed_at,
        builder_tree_hash=tree_hash,
        builder_blob_hashes=blob_hashes,
        generation_time_source=generation_time_source,
        generation_time_value=generation_time_value,
    )
    write_reference_statistics(artifact, args.output, replace_existing=args.replace_existing)
    print(_reference_summary(artifact, args.output))
    return EXIT_OK


def _validate_reference_stats(args: argparse.Namespace) -> int:
    expected = _builder_revision(require_clean=False) if args.require_current_builder else None
    artifact = validate_reference_statistics(args.path, expected_builder_commit=expected)
    print(_reference_summary(artifact, args.path))
    return EXIT_OK


def _validate_training_data(args: argparse.Namespace) -> int:
    summary = _run_constrained_training_validation(
        args.path, expected_builder_commit=args.expected_builder_commit,
    )
    print(json.dumps(summary, sort_keys=True, separators=(",", ":")))
    return EXIT_OK


def _run_constrained_training_validation(
    path: Path,
    *,
    expected_builder_commit: str | None,
) -> dict[str, object]:
    command = [sys.executable, "-m", "analysis_tools.model_v2.training_worker", "validate", str(path)]
    if expected_builder_commit is not None:
        command.append(expected_builder_commit)
    process = subprocess.Popen(
        command, cwd=Path(__file__).resolve().parents[2], text=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    deadline = time.monotonic() + 300
    while process.poll() is None:
        if time.monotonic() >= deadline:
            process.kill()
            process.communicate()
            raise TrainingDataError("constrained training validation timed out")
        try:
            usage = subprocess.run(
                ["/bin/ps", "-o", "rss=", "-p", str(process.pid)], text=True,
                capture_output=True, check=False,
            ).stdout.strip()
        except OSError:
            # The worker still has RLIMIT_AS/RLIMIT_CPU caps. Some managed
            # runtimes deny launching /bin/ps, so the optional RSS watchdog
            # must not make an otherwise valid publication unverifiable.
            usage = ""
        if usage and int(usage) * 1024 > 4 * 1024 * 1024 * 1024:
            process.kill()
            process.communicate()
            raise TrainingDataError("constrained training validation exceeded memory limit")
        time.sleep(0.02)
    stdout, stderr = process.communicate()
    if process.returncode != 0:
        message = stderr.strip().removeprefix("error: ")
        raise TrainingDataError(message or "constrained training validation failed")
    if len(stdout.encode("utf-8")) > 1024 * 1024:
        raise TrainingDataError("constrained training validation output exceeds limit")
    try:
        value = json.loads(stdout)
    except json.JSONDecodeError as error:
        raise TrainingDataError("constrained training validation returned invalid JSON") from error
    if type(value) is not dict or set(value) != {"builder_commit", "row_counts", "training_hash"}:
        raise TrainingDataError("constrained training validation summary is invalid")
    return value


def _reference_summary(artifact: object, path: Path) -> str:
    return json.dumps({
        "builder_commit": artifact.builder_commit,
        "content_hash": artifact.content_hash,
        "path": str(path),
        "relief_runs_per_inning": artifact.league_relief_runs_per_inning,
        "run_expectancy_state_count": len(artifact.run_expectancy),
        "scoreboard_conversion_cutpoints": [artifact.scoreboard_conversion_cutpoints.lower, artifact.scoreboard_conversion_cutpoints.upper],
        "source_hash_digest": artifact.source_hash_digest,
        "traffic_cutpoints": [artifact.traffic_cutpoints.lower, artifact.traffic_cutpoints.upper],
        "training_hash": artifact.training_hash,
        "training_range": [artifact.training_first_date.isoformat(), artifact.training_last_date.isoformat()],
        "training_row_counts": dict(artifact.row_counts),
    }, sort_keys=True, separators=(",", ":"))


def _read_json_object(path: Path | None, label: str) -> dict[str, Any]:
    if path is None:
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ShadowValidationError(f"cannot read {label}: {path}") from error
    if not isinstance(value, dict):
        raise ShadowValidationError(f"{label} must contain an object")
    return value


def _json_hash(value: Any, label: str) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _file_hash(path: Path | None, label: str) -> str | None:
    if path is None:
        return None
    try:
        return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError as error:
        raise ShadowValidationError(f"cannot read {label}: {path}") from error


def _freeze_hash(path: Path | None) -> str | None:
    if path is None:
        return None
    value = _read_json_object(path, "V1 freeze metadata")
    raw = value.get("sha256")
    if type(raw) is str and len(raw) == 64:
        return "sha256:" + raw
    return raw


def _builder_revision(*, require_clean: bool) -> str:
    root = Path(__file__).resolve().parents[2]
    builder_files = [
        "analysis_tools/model_v2/training_data.py",
        "analysis_tools/model_v2/training_store.py",
        "analysis_tools/model_v2/reference_stats.py",
        "analysis_tools/model_v2/sources.py",
    ]
    if require_clean:
        status = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=all", "--", *builder_files],
            cwd=root, text=True, capture_output=True, check=True,
        ).stdout.strip()
        if status:
            raise ReferenceStatsError("builder implementation is dirty or uncommitted")
    revision = subprocess.run(
        ["git", "log", "-1", "--format=%H", "--", *builder_files],
        cwd=root, text=True, capture_output=True, check=True,
    ).stdout.strip()
    if len(revision) != 40:
        raise ReferenceStatsError("cannot determine committed builder revision")
    return revision


def _calibration_builder_revision(*, require_clean: bool) -> str:
    try:
        return calibration_builder_revision(require_clean=require_clean)
    except HandoffResidualRevisionError as error:
        raise ReferenceStatsError(str(error)) from error


def _builder_commit_timestamp(revision: str):
    root = Path(__file__).resolve().parents[2]
    value = subprocess.run(
        ["git", "show", "-s", "--format=%cI", revision],
        cwd=root, text=True, capture_output=True, check=True,
    ).stdout.strip()
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as error:
        raise ReferenceStatsError("builder commit timestamp is invalid") from error
    return parsed.astimezone(timezone(timedelta(hours=9)))


def _builder_identity(revision: str) -> tuple[datetime, str, tuple[tuple[str, str], ...]]:
    root = Path(__file__).resolve().parents[2]
    paths = (
        "analysis_tools/model_v2/reference_stats.py",
        "analysis_tools/model_v2/sources.py",
        "analysis_tools/model_v2/training_data.py",
        "analysis_tools/model_v2/training_store.py",
    )
    tree_hash = subprocess.run(
        ["git", "show", "-s", "--format=%T", revision], cwd=root,
        text=True, capture_output=True, check=True,
    ).stdout.strip()
    blobs = tuple(
        (path, subprocess.run(
            ["git", "rev-parse", f"{revision}:{path}"], cwd=root,
            text=True, capture_output=True, check=True,
        ).stdout.strip())
        for path in paths
    )
    if len(tree_hash) != 40 or any(len(digest) != 40 for _, digest in blobs):
        raise ReferenceStatsError("cannot determine committed builder tree/blob identity")
    return _builder_commit_timestamp(revision), tree_hash, blobs


def _generation_timestamp(value: str | None, fallback: datetime) -> tuple[datetime, str, str]:
    if value is not None:
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError as error:
            raise ReferenceStatsError("generated-at must be an aware ISO timestamp") from error
        if parsed.tzinfo is None:
            raise ReferenceStatsError("generated-at must be an aware ISO timestamp")
        return parsed.astimezone(timezone(timedelta(hours=9))), "explicit-cli", value
    epoch = os.environ.get("SOURCE_DATE_EPOCH")
    if epoch is not None:
        try:
            seconds = int(epoch)
            parsed = datetime.fromtimestamp(seconds, timezone.utc)
        except (ValueError, OverflowError, OSError) as error:
            raise ReferenceStatsError("SOURCE_DATE_EPOCH must be a valid Unix timestamp") from error
        return parsed.astimezone(timezone(timedelta(hours=9))), "source-date-epoch", epoch
    return fallback, "builder-commit-default", fallback.isoformat()


def _require_file(path: Path, label: str) -> None:
    if not path.is_file():
        raise SourceValidationError(f"{label} file does not exist: {path}")


def _require_directory(path: Path, label: str) -> None:
    if not path.is_dir():
        raise SourceValidationError(f"{label} directory does not exist: {path}")


__all__ = ["build_parser", "main"]
