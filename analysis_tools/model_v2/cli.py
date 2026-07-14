"""Command-line entry points for KBO model V2 source caching and preflight."""

from __future__ import annotations

import argparse
from datetime import date, timedelta
import json
from pathlib import Path
import sys

from analysis_tools.model_v2.sources import (
    NaverHttpClient,
    NaverSourceAdapter,
    SourceError,
    SourcePreflight,
    SourceSnapshotCache,
    SourceValidationError,
    write_inventory,
)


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
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
        start = _iso_date(args.start, "start")
        end = _iso_date(args.end, "end")
        _validate_range(start, end)
        if args.command == "cache-sources":
            return _cache_sources(args, start, end)
        return _preflight_sources(args, start, end)
    except SourceValidationError as error:
        print(f"error: {error}", file=sys.stderr)
        return EXIT_USAGE
    except SourceError as error:
        print(f"source error: {error}", file=sys.stderr)
        return EXIT_SOURCE_ERROR
    except (OSError, ValueError) as error:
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
    if (end - start).days + 1 > 366:
        raise SourceValidationError("date range must not exceed 366 days")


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


def _require_file(path: Path, label: str) -> None:
    if not path.is_file():
        raise SourceValidationError(f"{label} file does not exist: {path}")


def _require_directory(path: Path, label: str) -> None:
    if not path.is_dir():
        raise SourceValidationError(f"{label} directory does not exist: {path}")


__all__ = ["build_parser", "main"]
