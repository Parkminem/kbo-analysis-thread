from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import io
import json
import math
import os
import re
import stat
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO


MAX_MANIFEST_BYTES = 4 * 1024 * 1024
MAX_MANIFEST_LINE_BYTES = 64 * 1024
MAX_MANIFEST_ROWS = 10_000
MAX_MANIFEST_TEXT = 4096
_MANIFEST_FIELDS = frozenset({
    "game_date",
    "phase",
    "game_key",
    "safe_game_key",
    "fetched_at",
    "source_url",
    "lineup_version",
    "raw_path",
    "normalized_path",
    "row_count",
    "raw_sha256",
    "normalized_sha256",
})


@dataclass(frozen=True)
class SnapshotPaths:
    raw_path: Path
    normalized_path: Path
    manifest_path: Path


class VisualBaseballCacheIntegrityError(RuntimeError):
    """The Visual Baseball files do not match one unique manifest commit."""


class VisualBaseballCacheDurabilityError(VisualBaseballCacheIntegrityError):
    """A required filesystem durability operation failed or is unsupported."""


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
        rows = self.normalize_payload(payload, metadata)
        raw_bytes = (json.dumps(envelope, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
        normalized_bytes = "".join(
            json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in rows
        ).encode("utf-8")
        manifest_record = {
            **metadata,
            "raw_path": str(paths.raw_path),
            "normalized_path": str(paths.normalized_path),
            "row_count": len(rows),
            "raw_sha256": hashlib.sha256(raw_bytes).hexdigest(),
            "normalized_sha256": hashlib.sha256(normalized_bytes).hexdigest(),
        }
        _ensure_durable_directory(self.root)
        _ensure_durable_directory(paths.manifest_path.parent)
        with _manifest_lock(paths.manifest_path, exclusive=True):
            _ensure_durable_directory(paths.raw_path.parent)
            _ensure_durable_directory(paths.normalized_path.parent)
            records = _read_manifest(paths.manifest_path) if paths.manifest_path.exists() else []
            matching_records = _manifest_records_for_paths(records, paths)
            committed = bool(matching_records)
            if len(matching_records) > 1 and not overwrite:
                raise VisualBaseballCacheIntegrityError(
                    "Visual Baseball snapshot has duplicate manifest commits"
                )
            if committed and (not paths.raw_path.is_file() or not paths.normalized_path.is_file()):
                raise VisualBaseballCacheIntegrityError(
                    "Visual Baseball manifest claims missing snapshot files"
                )
            if committed and not overwrite:
                raise FileExistsError(
                    f"snapshot already exists: {paths.raw_path}. "
                    "Pass overwrite=True only when intentionally replacing it."
                )
            previous_raw = paths.raw_path.read_bytes() if committed else None
            previous_normalized = paths.normalized_path.read_bytes() if committed else None
            previous_manifest = (
                _serialize_manifest_records(records, expected_date=paths.manifest_path.parent.name)
                if records
                else None
            )
            if not committed:
                _remove_published_file(paths.raw_path)
                _remove_published_file(paths.normalized_path)
            next_manifest_bytes = _manifest_bytes_with_replacement(
                records, paths, manifest_record
            )

            raw_temp: Path | None = None
            normalized_temp: Path | None = None
            manifest_temp: Path | None = None
            publication_started = False
            manifest_published = False
            try:
                raw_temp = _write_temp(paths.raw_path, raw_bytes)
                normalized_temp = _write_temp(paths.normalized_path, normalized_bytes)
                os.replace(raw_temp, paths.raw_path)
                raw_temp = None
                publication_started = True
                os.replace(normalized_temp, paths.normalized_path)
                normalized_temp = None
                _fsync_directory(paths.raw_path.parent)
                _fsync_directory(paths.normalized_path.parent)
                manifest_temp = _write_temp(paths.manifest_path, next_manifest_bytes)
                os.replace(manifest_temp, paths.manifest_path)
                manifest_temp = None
                manifest_published = True
                _fsync_directory(paths.manifest_path.parent)
            except Exception:
                try:
                    if publication_started:
                        if committed:
                            _replace_with_bytes(paths.raw_path, previous_raw)
                            _replace_with_bytes(paths.normalized_path, previous_normalized)
                        else:
                            _remove_published_file(paths.raw_path)
                            _remove_published_file(paths.normalized_path)
                    if manifest_published:
                        if previous_manifest is None:
                            _remove_published_file(paths.manifest_path)
                        else:
                            _replace_with_bytes(paths.manifest_path, previous_manifest)
                except Exception as rollback_error:
                    raise VisualBaseballCacheDurabilityError(
                        "Visual Baseball snapshot rollback could not be made durable"
                    ) from rollback_error
                raise
            finally:
                for temp_path in (raw_temp, normalized_temp, manifest_temp):
                    if temp_path is not None:
                        _remove_if_file(temp_path)

        return paths

    def load_snapshot(self, *, game_date: str, phase: str, game_key: str) -> dict[str, Any]:
        paths = self._paths(game_date=game_date, phase=phase, game_key=game_key)
        if not paths.manifest_path.parent.exists():
            raise FileNotFoundError(f"snapshot not found: {paths.raw_path}")
        with _manifest_lock(paths.manifest_path, exclusive=False):
            if not paths.manifest_path.is_file():
                if paths.raw_path.exists() or paths.normalized_path.exists():
                    raise VisualBaseballCacheIntegrityError(
                        "Visual Baseball snapshot files exist without a manifest commit"
                    )
                raise FileNotFoundError(f"snapshot not found: {paths.raw_path}")
            records = _read_manifest(paths.manifest_path)
            matching = _manifest_records_for_paths(records, paths)
            if len(matching) != 1:
                raise VisualBaseballCacheIntegrityError(
                    "Visual Baseball snapshot requires one unique manifest commit"
                )
            raw_bytes = _verified_snapshot_bytes(paths, matching[0])
            try:
                snapshot = json.loads(raw_bytes.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as error:
                raise VisualBaseballCacheIntegrityError(
                    "Visual Baseball raw snapshot is not valid JSON"
                ) from error
            if not isinstance(snapshot, dict):
                raise VisualBaseballCacheIntegrityError(
                    "Visual Baseball raw snapshot envelope must be an object"
                )
            return snapshot

    def manifest_records(self, *, game_date: str) -> list[dict[str, Any]]:
        manifest_path = self.root / game_date / "manifest.jsonl"
        if not manifest_path.parent.exists():
            return []
        with _manifest_lock(manifest_path, exclusive=False):
            if not manifest_path.exists():
                return []
            return _read_manifest(manifest_path)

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
            pitch_source = cls._response_source(raw, "pitch_responses", "stuffStats")
            pitch_responses = cls._normalize_responses(
                pitch_source,
                raw=raw,
                metadata=metadata,
                label_keys=("label", "stuff", "pitch_type"),
                opportunity_keys=("opportunities", "total"),
                response_name="pitch",
            )
            velocity_source = cls._response_source(raw, "velocity_responses", "velocityAvg")
            velocity_responses = cls._normalize_responses(
                velocity_source,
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

    @staticmethod
    def _response_source(row: dict[str, Any], primary: str, legacy: str) -> Any:
        if primary in row and row[primary] is not None:
            return row[primary]
        if legacy in row and row[legacy] is not None:
            return row[legacy]
        return []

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


@contextmanager
def _manifest_lock(manifest_path: Path, *, exclusive: bool):
    """Lock one date manifest; callers never acquire more than one date lock."""
    lock_path = manifest_path.with_name(f".{manifest_path.name}.lock")
    with lock_path.open("a+b") as lock:
        operation = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        fcntl.flock(lock.fileno(), operation)
        try:
            yield
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _ensure_durable_directory(path: Path) -> None:
    """Create a real directory chain and persist each new parent entry."""
    target = Path(os.path.abspath(os.fspath(path)))
    missing: list[Path] = []
    current = target
    while True:
        try:
            _require_real_directory(current)
            break
        except FileNotFoundError:
            if current.parent == current:
                raise VisualBaseballCacheIntegrityError(
                    f"Visual Baseball cache path has no existing directory ancestor: {target}"
                )
            missing.append(current)
            current = current.parent

    created: list[Path] = []
    retained_parent: Path | None = None
    try:
        for directory in reversed(missing):
            created_directory = False
            try:
                os.mkdir(directory)
            except FileExistsError:
                pass
            except OSError as error:
                raise VisualBaseballCacheIntegrityError(
                    f"Visual Baseball cache path could not become a real directory: {directory}"
                ) from error
            else:
                created.append(directory)
                created_directory = True
            _require_real_directory(directory)
            if not created_directory:
                retained_parent = directory.parent
            _fsync_directory(directory.parent)
            retained_parent = None
    except Exception:
        try:
            _rollback_created_directories(created)
            if retained_parent is not None:
                _fsync_directory(retained_parent)
        except Exception as rollback_error:
            raise VisualBaseballCacheDurabilityError(
                "Visual Baseball directory creation rollback could not be made durable"
            ) from rollback_error
        raise


def _require_real_directory(path: Path) -> None:
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        raise
    except OSError as error:
        raise VisualBaseballCacheIntegrityError(
            f"Visual Baseball cache path is not a real directory: {path}"
        ) from error
    if stat.S_ISLNK(mode) or not stat.S_ISDIR(mode):
        raise VisualBaseballCacheIntegrityError(
            f"Visual Baseball cache path is not a real directory: {path}"
        )


def _rollback_created_directories(created: list[Path]) -> None:
    for directory in reversed(created):
        try:
            directory.rmdir()
        except FileNotFoundError:
            continue
        except OSError:
            # A concurrent creator may have begun using the directory. Persist
            # the retained entry rather than removing another writer's state.
            _fsync_directory(directory.parent)
        else:
            _fsync_directory(directory.parent)


def _read_manifest(path: Path) -> list[dict[str, Any]]:
    try:
        with path.open("rb") as source:
            return _parse_manifest_stream(source, expected_date=path.parent.name)
    except OSError as error:
        raise VisualBaseballCacheIntegrityError(
            f"Visual Baseball manifest could not be read: {path}"
        ) from error


def _parse_manifest_stream(
    source: BinaryIO,
    *,
    expected_date: str,
) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    logical_keys: set[tuple[str, str, str]] = set()
    raw_paths: set[str] = set()
    normalized_paths: set[str] = set()
    total_bytes = 0
    while True:
        line = source.readline(MAX_MANIFEST_LINE_BYTES + 1)
        if not line:
            break
        total_bytes += len(line)
        if total_bytes > MAX_MANIFEST_BYTES:
            raise VisualBaseballCacheIntegrityError(
                "Visual Baseball manifest exceeds total byte limit"
            )
        if len(line) > MAX_MANIFEST_LINE_BYTES:
            raise VisualBaseballCacheIntegrityError(
                "Visual Baseball manifest line exceeds byte limit"
            )
        if not line.strip():
            raise VisualBaseballCacheIntegrityError(
                "Visual Baseball manifest contains a blank row"
            )
        if len(records) >= MAX_MANIFEST_ROWS:
            raise VisualBaseballCacheIntegrityError(
                "Visual Baseball manifest exceeds maximum rows"
            )
        try:
            record = json.loads(
                line.decode("utf-8"), object_pairs_hook=_unique_manifest_object
            )
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise VisualBaseballCacheIntegrityError(
                "Visual Baseball manifest is not valid UTF-8 JSONL"
            ) from error
        record = _validate_manifest_record(record, expected_date=expected_date)
        logical_key = (
            record["game_date"],
            record["phase"],
            record["safe_game_key"],
        )
        if (
            logical_key in logical_keys
            or record["raw_path"] in raw_paths
            or record["normalized_path"] in normalized_paths
        ):
            raise VisualBaseballCacheIntegrityError(
                "Visual Baseball manifest contains a duplicate logical snapshot/path row"
            )
        logical_keys.add(logical_key)
        raw_paths.add(record["raw_path"])
        normalized_paths.add(record["normalized_path"])
        records.append(record)
    if not records:
        raise VisualBaseballCacheIntegrityError(
            "Visual Baseball manifest must contain at least one row"
        )
    return records


def _unique_manifest_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise VisualBaseballCacheIntegrityError(
                f"Visual Baseball manifest contains duplicate JSON key: {key}"
            )
        result[key] = value
    return result


def _validate_manifest_record(record: Any, *, expected_date: str) -> dict[str, Any]:
    if not isinstance(record, dict) or set(record) != _MANIFEST_FIELDS:
        raise VisualBaseballCacheIntegrityError(
            "Visual Baseball manifest row has invalid fields"
        )
    for field in (
        "game_date",
        "phase",
        "game_key",
        "safe_game_key",
        "fetched_at",
        "source_url",
        "raw_path",
        "normalized_path",
    ):
        value = record[field]
        if not isinstance(value, str) or not value or len(value) > MAX_MANIFEST_TEXT:
            raise VisualBaseballCacheIntegrityError(
                f"Visual Baseball manifest {field} is invalid"
            )
    if record["game_date"] != expected_date:
        raise VisualBaseballCacheIntegrityError(
            "Visual Baseball manifest game date disagrees with its directory"
        )
    try:
        datetime.strptime(record["game_date"], "%Y-%m-%d")
        fetched_at = datetime.fromisoformat(record["fetched_at"])
    except ValueError as error:
        raise VisualBaseballCacheIntegrityError(
            "Visual Baseball manifest date/timestamp is invalid"
        ) from error
    if fetched_at.tzinfo is None or fetched_at.utcoffset() is None:
        raise VisualBaseballCacheIntegrityError(
            "Visual Baseball manifest fetched_at must include an offset"
        )
    if record["safe_game_key"] != VisualBaseballCache.safe_game_key(record["game_key"]):
        raise VisualBaseballCacheIntegrityError(
            "Visual Baseball manifest safe game key is inconsistent"
        )
    lineup_version = record["lineup_version"]
    if lineup_version is not None and (
        not isinstance(lineup_version, str)
        or not lineup_version
        or len(lineup_version) > MAX_MANIFEST_TEXT
    ):
        raise VisualBaseballCacheIntegrityError(
            "Visual Baseball manifest lineup_version is invalid"
        )
    if type(record["row_count"]) is not int or record["row_count"] < 0:
        raise VisualBaseballCacheIntegrityError(
            "Visual Baseball manifest row_count is invalid"
        )
    for field in ("raw_sha256", "normalized_sha256"):
        if not isinstance(record[field], str) or not re.fullmatch(r"[0-9a-f]{64}", record[field]):
            raise VisualBaseballCacheIntegrityError(
                f"Visual Baseball manifest {field} is invalid"
            )
    raw_path = Path(record["raw_path"])
    normalized_path = Path(record["normalized_path"])
    if (
        raw_path.name != f'{record["safe_game_key"]}.json'
        or raw_path.parent.name != "raw"
        or raw_path.parent.parent.name != record["phase"]
        or normalized_path.name != f'{record["safe_game_key"]}.jsonl'
        or normalized_path.parent.name != "normalized"
        or normalized_path.parent.parent.name != record["phase"]
    ):
        raise VisualBaseballCacheIntegrityError(
            "Visual Baseball manifest snapshot paths are inconsistent"
        )
    return record


def _manifest_records_for_paths(
    records: list[dict[str, Any]], paths: SnapshotPaths
) -> list[dict[str, Any]]:
    return [
        record
        for record in records
        if record.get("raw_path") == str(paths.raw_path)
        and record.get("normalized_path") == str(paths.normalized_path)
    ]


def _manifest_bytes_with_replacement(
    records: list[dict[str, Any]],
    paths: SnapshotPaths,
    replacement: dict[str, Any],
) -> bytes:
    result: list[dict[str, Any]] = []
    replaced = False
    for record in records:
        matches = (
            record.get("raw_path") == str(paths.raw_path)
            and record.get("normalized_path") == str(paths.normalized_path)
        )
        if matches:
            if not replaced:
                result.append(replacement)
                replaced = True
            continue
        result.append(record)
    if not replaced:
        result.append(replacement)
    return _serialize_manifest_records(
        result, expected_date=paths.manifest_path.parent.name
    )


def _serialize_manifest_records(
    records: list[dict[str, Any]],
    *,
    expected_date: str,
) -> bytes:
    data = "".join(
        json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
        for record in records
    ).encode("utf-8")
    _parse_manifest_stream(io.BytesIO(data), expected_date=expected_date)
    return data


def _verified_snapshot_bytes(paths: SnapshotPaths, record: dict[str, Any]) -> bytes:
    if not paths.raw_path.is_file() or not paths.normalized_path.is_file():
        raise VisualBaseballCacheIntegrityError(
            "Visual Baseball manifest claims missing snapshot files"
        )
    raw_bytes = paths.raw_path.read_bytes()
    normalized_bytes = paths.normalized_path.read_bytes()
    for field, content in (
        ("raw_sha256", raw_bytes),
        ("normalized_sha256", normalized_bytes),
    ):
        expected = record.get(field)
        if (
            not isinstance(expected, str)
            or not re.fullmatch(r"[0-9a-f]{64}", expected)
            or hashlib.sha256(content).hexdigest() != expected
        ):
            raise VisualBaseballCacheIntegrityError(
                f"Visual Baseball snapshot {field} mismatch"
            )
    row_count = record.get("row_count")
    if type(row_count) is not int or row_count < 0:
        raise VisualBaseballCacheIntegrityError(
            "Visual Baseball manifest row count is invalid"
        )
    if len([line for line in normalized_bytes.splitlines() if line.strip()]) != row_count:
        raise VisualBaseballCacheIntegrityError(
            "Visual Baseball normalized row count mismatch"
        )
    return raw_bytes


def _write_temp(destination: Path, data: bytes) -> Path:
    _require_real_directory(destination.parent)
    descriptor, name = tempfile.mkstemp(prefix=f".{destination.name}.", dir=destination.parent)
    try:
        with os.fdopen(descriptor, "wb") as target:
            target.write(data)
            target.flush()
            os.fsync(target.fileno())
    except Exception:
        _remove_if_file(Path(name))
        raise
    return Path(name)


def _replace_with_bytes(destination: Path, data: bytes | None) -> None:
    if data is None:
        _remove_published_file(destination)
        return
    temp_path = _write_temp(destination, data)
    try:
        os.replace(temp_path, destination)
        _fsync_directory(destination.parent)
    finally:
        _remove_if_file(temp_path)


def _remove_published_file(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        return
    _fsync_directory(path.parent)


def _fsync_directory(path: Path) -> None:
    if not hasattr(os, "O_DIRECTORY"):
        raise VisualBaseballCacheDurabilityError(
            "directory fsync is unsupported on this platform"
        )
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    except OSError as error:
        raise VisualBaseballCacheDurabilityError(
            f"could not open directory for fsync: {path}"
        ) from error
    try:
        os.fsync(descriptor)
    except OSError as error:
        raise VisualBaseballCacheDurabilityError(
            f"directory fsync failed: {path}"
        ) from error
    finally:
        os.close(descriptor)


def _remove_if_file(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass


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
