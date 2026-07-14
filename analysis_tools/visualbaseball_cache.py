from __future__ import annotations

import argparse
import json
import math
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
            pitch_responses = cls._normalize_responses(
                raw.get("pitch_responses", raw.get("stuffStats", [])),
                raw=raw,
                metadata=metadata,
                label_keys=("label", "stuff", "pitch_type"),
                opportunity_keys=("opportunities", "total"),
                response_name="pitch",
            )
            velocity_source = raw.get("velocity_responses")
            if velocity_source is None and isinstance(raw.get("velocityAvg"), list):
                velocity_source = raw["velocityAvg"]
            velocity_responses = cls._normalize_responses(
                velocity_source or [],
                raw=raw,
                metadata=metadata,
                label_keys=("label", "band", "velocity_band"),
                opportunity_keys=("opportunities", "abs"),
                response_name="velocity",
            )
            pitch_scalar = cls._first(
                raw,
                "pitch_type_avg",
                "pitch_avg",
                "pitch_response_avg",
                "pitchTypeAvg",
                "구종타율",
            )
            velocity_scalar = cls._first_scalar(
                raw,
                "velocity_avg",
                "velocity_response_avg",
                "speed_avg",
                "velocityAvg",
                "구속타율",
            )
            pitch_scalar = cls._validate_legacy_avg(pitch_scalar, "pitch_type_avg")
            velocity_scalar = cls._validate_legacy_avg(velocity_scalar, "velocity_avg")
            pitch_sample = cls._first(raw, "pitch_sample", "pitch_ab", "pitchSample")
            velocity_sample = cls._first(
                raw,
                "velocity_sample",
                "velocity_ab",
                "velocitySample",
            )
            pitch_sample = cls._validate_legacy_sample(pitch_sample, "pitch_sample")
            velocity_sample = cls._validate_legacy_sample(velocity_sample, "velocity_sample")
            if pitch_responses:
                pitch_scalar = pitch_scalar if pitch_scalar is not None else cls._weighted_avg(pitch_responses)
                pitch_sample = pitch_sample if pitch_sample is not None else sum(item["opportunities"] for item in pitch_responses)
            if velocity_responses:
                velocity_scalar = velocity_scalar if velocity_scalar is not None else cls._weighted_avg(velocity_responses)
                velocity_sample = velocity_sample if velocity_sample is not None else sum(item["opportunities"] for item in velocity_responses)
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
                "pitch_type_avg": pitch_scalar,
                "velocity_avg": velocity_scalar,
                "pitch_sample": pitch_sample,
                "velocity_sample": velocity_sample,
                "pitch_responses": pitch_responses,
                "velocity_responses": velocity_responses,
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

    @staticmethod
    def _first_scalar(row: dict[str, Any], *keys: str) -> Any:
        for key in keys:
            if key in row and not isinstance(row[key], (dict, list, tuple)):
                return row[key]
        return None

    @classmethod
    def _normalize_responses(
        cls,
        value: Any,
        *,
        raw: dict[str, Any],
        metadata: dict[str, Any],
        label_keys: tuple[str, ...],
        opportunity_keys: tuple[str, ...],
        response_name: str,
    ) -> list[dict[str, Any]]:
        if not isinstance(value, list):
            raise ValueError(f"{response_name} responses must be an array")
        if len(value) > 256:
            raise ValueError(f"{response_name} response count exceeds maximum")
        result: list[dict[str, Any]] = []
        seen: set[str] = set()
        profile_url = cls._first(raw, "profile_url", "profileUrl", "url")
        for item in value:
            if not isinstance(item, dict):
                raise ValueError(f"{response_name} response must be an object")
            label = cls._first(item, *label_keys)
            if not isinstance(label, str) or not label.strip() or len(label) > 128:
                raise ValueError(f"{response_name} response label is invalid")
            label = label.strip()
            if label in seen:
                raise ValueError(f"duplicate {response_name} response label")
            opportunities = cls._first(item, *opportunity_keys)
            if type(opportunities) is not int or opportunities < 0:
                raise ValueError(f"{response_name} opportunities must be a nonnegative integer")
            avg = cls._first(item, "avg", "average", "AVG")
            if type(avg) not in (int, float) or type(avg) is bool or not math.isfinite(float(avg)) or not 0 <= float(avg) <= 1:
                raise ValueError(f"{response_name} AVG must be between 0 and 1")
            result.append(
                {
                    "label": label,
                    "avg": float(avg),
                    "opportunities": opportunities,
                    "profile_url": cls._first(item, "profile_url", "profileUrl") or profile_url,
                    "fetched_at": metadata["fetched_at"],
                }
            )
            seen.add(label)
        return result

    @staticmethod
    def _weighted_avg(responses: list[dict[str, Any]]) -> float | None:
        opportunities = sum(item["opportunities"] for item in responses)
        if opportunities == 0:
            return None
        return sum(item["avg"] * item["opportunities"] for item in responses) / opportunities

    @staticmethod
    def _validate_legacy_avg(value: Any, label: str) -> float | None:
        if value is None:
            return None
        if type(value) not in (int, float) or type(value) is bool or not math.isfinite(float(value)) or not 0 <= float(value) <= 1:
            raise ValueError(f"{label} must be a finite number between 0 and 1")
        return float(value)

    @staticmethod
    def _validate_legacy_sample(value: Any, label: str) -> int | None:
        if value is None:
            return None
        if type(value) is not int or value < 0:
            raise ValueError(f"{label} must be an actual nonnegative integer opportunity count")
        return value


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
