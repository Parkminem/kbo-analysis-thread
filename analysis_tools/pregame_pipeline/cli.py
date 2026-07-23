"""Compact JSON command line interface for the pregame pipeline."""

from __future__ import annotations

import argparse
from datetime import date
import json
from pathlib import Path

from .orchestrator import PipelineOptions, finalize_day, prepare_day
from .publisher import PublishOptions, V1InputRequiredError, publish_day


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def main(argv=None) -> int:
    try:
        args = _parser().parse_args(argv)
        if args.command == "prepare":
            run = prepare_day(_pipeline_options(args, lineup_path=None))
            payload = _run_payload(run)
        elif args.command == "finalize":
            run = finalize_day(_pipeline_options(args, lineup_path=Path(args.lineups)))
            payload = _run_payload(run)
        else:
            repository_root, fitted_path, config_path = _runtime_paths(args)
            published = publish_day(
                PublishOptions(
                    repository_root=repository_root,
                    game_date=_game_date(args.date),
                    run_id=args.run_id,
                    v1_root=Path(args.v1_root),
                    fitted_path=fitted_path,
                    config_path=config_path,
                )
            )
            payload = {
                "status": "complete",
                "run_id": published.run_id,
                "published_root": str(published.root),
                "checksums": published.checksums,
            }
        _emit(payload)
        return _exit_code(payload["status"])
    except V1InputRequiredError as error:
        _emit({
            "status": "v1_input_required",
            "analysis_packet": str(error.analysis_packet),
            "missing_game_ids": list(error.missing_game_ids),
        })
        return 3
    except (OSError, TypeError, ValueError) as error:
        _emit({"status": "invalid_contract", "error": str(error)})
        return 2


def _parser():
    parser = _ArgumentParser(prog="pregame_pipeline", add_help=False)
    commands = parser.add_subparsers(dest="command", required=True)
    prepare = commands.add_parser("prepare", add_help=False)
    finalize = commands.add_parser("finalize", add_help=False)
    publish = commands.add_parser("publish", add_help=False)
    for command in (prepare, finalize):
        command.add_argument("--date", required=True)
        command.add_argument("--expected-lineups", required=True)
        command.add_argument("--repo")
        command.add_argument("--fitted")
        command.add_argument("--config")
    finalize.add_argument("--lineups", required=True)
    finalize.add_argument("--v1-root")
    finalize.add_argument("--verify-full-recompute", action="store_true")
    publish.add_argument("--date", required=True)
    publish.add_argument("--run-id", required=True)
    publish.add_argument("--v1-root", required=True)
    publish.add_argument("--repo")
    publish.add_argument("--fitted")
    publish.add_argument("--config")
    return parser


def _pipeline_options(args, *, lineup_path):
    repository_root, fitted_path, config_path = _runtime_paths(args)
    return PipelineOptions(
        repository_root=repository_root,
        game_date=_game_date(args.date),
        lineup_path=lineup_path,
        expected_lineup_path=Path(args.expected_lineups),
        v1_root=Path(args.v1_root) if getattr(args, "v1_root", None) else None,
        fitted_path=fitted_path,
        config_path=config_path,
        verify_full_recompute=bool(getattr(args, "verify_full_recompute", False)),
    )


def _runtime_paths(args):
    repository_root = Path(args.repo) if args.repo else Path.cwd()
    fitted_path = (
        Path(args.fitted)
        if args.fitted
        else repository_root / "data/fitted/v2-initial.json"
    )
    config_path = (
        Path(args.config)
        if args.config
        else repository_root / "config/model_v2.yaml"
    )
    return repository_root, fitted_path, config_path


def _game_date(value):
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError("date must be a canonical ISO date")
    return parsed


def _run_payload(run):
    return {
        "status": run.status,
        "run_id": run.run_id,
        "game_date": run.game_date.isoformat(),
        "counts": run.counts,
        "parity": run.parity,
        "v2_counts": run.v2_counts,
        "analysis_packet": str(run.staging_root / "analysis-packet.json"),
    }


def _exit_code(status):
    return {
        "complete": 0,
        "prepared": 0,
        "partial": 0,
        "v1_input_required": 3,
        "parity_failure": 4,
        "blocked": 5,
    }.get(status, 2)


def _emit(payload):
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
