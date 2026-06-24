from __future__ import annotations

import argparse
import json
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class SnapshotPaths:
    raw_path: Path
    normalized_path: Path
    manifest_path: Path


class VisualBaseballCache:
    """Persist Visual Baseball snapshots for analysis and postgame review."""

    def __init__(self, root: Path | str = Path("cache/visualbaseball")):
        self.root = Path(root)

    def save_snapshot(
        self,
        *,
        game_date: str,
        phase: str,
        game_key: str,
        payload: dict[str, Any] | list[dict[str, Any]],
        fetched_at: str | None = None,
        source_url: str = "https://visualbaseball.com/",
        lineup_version: str | None = None,
        overwrite: bool = False,
    ) -> SnapshotPaths:
        paths = self._paths(game_date=game_date, phase=phase, game_key=game_key)
        if paths.raw_path.exists() and not overwrite:
            raise FileExistsError(
                f"snapshot already exists: {paths.raw_path}. "
                "Pass overwrite=True only when intentionally replacing it."
            )

        fetched_at = fetched_at or datetime.now().astimezone().isoformat(timespec="seconds")
        metadata = {
            "game_date": game_date,
            "phase": phase,
            "game_key": game_key,
            "safe_game_key": self.safe_game_key(game_key),
            "fetched_at": fetched_at,
            "source_url": source_url,
            "lineup_version": lineup_version,
        }
        envelope = {"metadata": metadata, "payload": payload}

        paths.raw_path.parent.mkdir(parents=True, exist_ok=True)
        paths.normalized_path.parent.mkdir(parents=True, exist_ok=True)
        paths.manifest_path.parent.mkdir(parents=True, exist_ok=True)

        paths.raw_path.write_text(
            json.dumps(envelope, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

        rows = self.normalize_payload(payload, metadata)
        paths.normalized_path.write_text(
            "".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in rows),
            encoding="utf-8",
        )

        manifest_record = {
            **metadata,
            "raw_path": str(paths.raw_path),
            "normalized_path": str(paths.normalized_path),
            "row_count": len(rows),
        }
        with paths.manifest_path.open("a", encoding="utf-8") as manifest:
            manifest.write(json.dumps(manifest_record, ensure_ascii=False, sort_keys=True) + "\n")

        return paths

    def load_snapshot(self, *, game_date: str, phase: str, game_key: str) -> dict[str, Any]:
        paths = self._paths(game_date=game_date, phase=phase, game_key=game_key)
        if not paths.raw_path.exists():
            raise FileNotFoundError(f"snapshot not found: {paths.raw_path}")
        return json.loads(paths.raw_path.read_text(encoding="utf-8"))

    def manifest_records(self, *, game_date: str) -> list[dict[str, Any]]:
        manifest_path = self.root / game_date / "manifest.jsonl"
        if not manifest_path.exists():
            return []
        return [
            json.loads(line)
            for line in manifest_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def _paths(self, *, game_date: str, phase: str, game_key: str) -> SnapshotPaths:
        safe_key = self.safe_game_key(game_key)
        base = self.root / game_date / phase
        return SnapshotPaths(
            raw_path=base / "raw" / f"{safe_key}.json",
            normalized_path=base / "normalized" / f"{safe_key}.jsonl",
            manifest_path=self.root / game_date / "manifest.jsonl",
        )

    @staticmethod
    def safe_game_key(game_key: str) -> str:
        key = re.sub(r"[^\w.-]+", "_", game_key.strip(), flags=re.UNICODE)
        key = re.sub(r"_+", "_", key).strip("_")
        return key or "game"

    @classmethod
    def normalize_payload(
        cls,
        payload: dict[str, Any] | list[dict[str, Any]],
        metadata: dict[str, Any],
    ) -> list[dict[str, Any]]:
        source_rows = cls._extract_rows(payload)
        rows: list[dict[str, Any]] = []
        for raw in source_rows:
            if not isinstance(raw, dict):
                continue
            row = {
                "snapshot_date": metadata["game_date"],
                "snapshot_phase": metadata["phase"],
                "game_key": metadata["game_key"],
                "fetched_at": metadata["fetched_at"],
                "source_url": metadata["source_url"],
                "lineup_version": metadata.get("lineup_version"),
                "team": cls._first(raw, "team", "team_name", "club"),
                "lineup_slot": cls._first(raw, "lineup_slot", "batting_order", "order", "slot"),
                "hitter": cls._first(raw, "hitter", "batter", "player", "player_name", "name"),
                "pitcher": cls._first(raw, "pitcher", "opposing_pitcher", "starter"),
                "pitch_type_avg": cls._first(
                    raw,
                    "pitch_type_avg",
                    "pitch_avg",
                    "pitch_response_avg",
                    "pitchTypeAvg",
                    "구종타율",
                ),
                "velocity_avg": cls._first(
                    raw,
                    "velocity_avg",
                    "velocity_response_avg",
                    "speed_avg",
                    "velocityAvg",
                    "구속타율",
                ),
                "pitch_sample": cls._first(raw, "pitch_sample", "pitch_pa", "pitch_ab", "pitchSample"),
                "velocity_sample": cls._first(
                    raw,
                    "velocity_sample",
                    "velocity_pa",
                    "velocity_ab",
                    "velocitySample",
                ),
            }
            rows.append(row)
        return rows

    @staticmethod
    def _extract_rows(payload: dict[str, Any] | list[dict[str, Any]]) -> list[Any]:
        if isinstance(payload, list):
            return payload
        for key in ("batters", "rows", "data", "items", "lineup"):
            value = payload.get(key)
            if isinstance(value, list):
                return value
        return []

    @staticmethod
    def _first(row: dict[str, Any], *keys: str) -> Any:
        for key in keys:
            if key in row:
                return row[key]
        return None


def _load_payload(path: Path) -> dict[str, Any] | list[dict[str, Any]]:
    return json.loads(path.read_text(encoding="utf-8"))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Cache Visual Baseball snapshots by date.")
    parser.add_argument("--root", default="cache/visualbaseball", help="cache root directory")

    subparsers = parser.add_subparsers(dest="command", required=True)

    save = subparsers.add_parser("save", help="save a raw and normalized snapshot")
    save.add_argument("--date", required=True, help="game date, e.g. 2026-06-25")
    save.add_argument("--phase", required=True, help="prelineup, confirmed, final, postgame_refetch")
    save.add_argument("--game-key", required=True, help="human-readable game key, e.g. SSG @ KT")
    save.add_argument("--payload", required=True, type=Path, help="JSON payload file to cache")
    save.add_argument("--fetched-at", help="ISO timestamp of the Visual Baseball fetch")
    save.add_argument("--source-url", default="https://visualbaseball.com/")
    save.add_argument("--lineup-version")
    save.add_argument("--overwrite", action="store_true")

    show = subparsers.add_parser("show", help="show snapshot metadata")
    show.add_argument("--date", required=True)
    show.add_argument("--phase", required=True)
    show.add_argument("--game-key", required=True)

    manifest = subparsers.add_parser("manifest", help="print manifest records for a date")
    manifest.add_argument("--date", required=True)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    cache = VisualBaseballCache(args.root)

    if args.command == "save":
        paths = cache.save_snapshot(
            game_date=args.date,
            phase=args.phase,
            game_key=args.game_key,
            payload=_load_payload(args.payload),
            fetched_at=args.fetched_at,
            source_url=args.source_url,
            lineup_version=args.lineup_version,
            overwrite=args.overwrite,
        )
        print(json.dumps({k: str(v) for k, v in paths.__dict__.items()}, ensure_ascii=False))
        return 0

    if args.command == "show":
        snapshot = cache.load_snapshot(game_date=args.date, phase=args.phase, game_key=args.game_key)
        print(json.dumps(snapshot["metadata"], ensure_ascii=False, indent=2, sort_keys=True))
        return 0

    if args.command == "manifest":
        print(json.dumps(cache.manifest_records(game_date=args.date), ensure_ascii=False, indent=2))
        return 0

    parser.error(f"unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
