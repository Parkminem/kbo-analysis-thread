"""Strict calibration training rows, coverage, and immutable preflight output."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, fields
from datetime import date, datetime, timedelta
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import tempfile
import time
from types import MappingProxyType
from typing import Any, Iterable, Mapping, Sequence

import pyarrow as pa
import pyarrow.parquet as pq

from analysis_tools.model_v2.sources import (
    NORMALIZER_REVISION,
    SourceCacheError,
    SourceSnapshotCache,
    canonical_json_hash,
    read_verified_source_envelope,
)
from analysis_tools.model_v2.training_data import (
    NormalizedHandoffLabel,
    NormalizedHistoricalGame,
    TrainingDataError,
    TrainingDataset,
    _deduplicate_terminal_states,
    _handoff_labels_from_cache,
    build_training_rows,
    load_normalized_source_cache,
    write_training_dataset,
)


INITIAL_TRAINING_WINDOW = (date(2024, 3, 1), date(2025, 12, 31))
INITIAL_VALIDATION_WINDOW = (date(2026, 3, 1), date(2026, 6, 18))
CALIBRATION_LOGICAL_SCHEMA_VERSION = "4.0"
CALIBRATION_GENERATION_SCHEMA = "calibration-training-generation.v1"
CALIBRATION_PREFLIGHT_SCHEMA = "calibration-preflight.v1"
CALIBRATION_MANIFEST = "calibration-training-manifest-v1.json"
CALIBRATION_CURRENT = "current"
MAX_JSON_BYTES = 32 * 1024 * 1024
MAX_SOURCE_FILES = 250_000

_SHA256 = re.compile(r"^sha256:[0-9a-f]{64}$")
_GENERATION_ID = re.compile(r"^g-[0-9a-f]{64}$")
_COMMIT = re.compile(r"^[0-9a-f]{40}$")
_GAME_ID = re.compile(r"^\d{8}-[A-Z0-9]+-[A-Z0-9]+(?:-G[12])?$")
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_REASON = re.compile(r"^[a-z][a-z0-9_]{0,127}$")

_CALIBRATION_FILES = MappingProxyType({
    "first-five-training": "first-five-training-v1.parquet",
    "handoff-training": "handoff-training-v1.parquet",
    "conversion-support-training": "conversion-support-training-v1.parquet",
})
_BASE_MANIFEST_COPY = "base-training-manifest-v3.json"


def _canonical_bytes(value: Any) -> bytes:
    try:
        return json.dumps(
            value, ensure_ascii=False, allow_nan=False, sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError) as error:
        raise ValueError(f"value is not bounded canonical JSON: {error}") from error


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while block := handle.read(1024 * 1024):
            digest.update(block)
    return "sha256:" + digest.hexdigest()


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _read_json(path: Path, label: str) -> tuple[dict[str, Any], bytes]:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"{label} must be a regular file: {path}")
    data = path.read_bytes()
    if len(data) > MAX_JSON_BYTES:
        raise ValueError(f"{label} exceeds size limit")
    try:
        value = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_object)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
        raise ValueError(f"{label} is invalid JSON: {error}") from error
    if type(value) is not dict:
        raise ValueError(f"{label} must contain an object")
    return value, data


def _write_atomic_json(path: Path, value: Mapping[str, Any]) -> None:
    data = _canonical_bytes(dict(value)) + b"\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(
        f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp"
    )
    try:
        with temporary.open("xb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def _kst(value: datetime, label: str) -> datetime:
    if type(value) is not datetime or value.tzinfo is None:
        raise ValueError(f"{label} must be an aware KST timestamp")
    if value.utcoffset() != timedelta(hours=9):
        raise ValueError(f"{label} must be a KST timestamp")
    return value


def _nonnegative_int(value: Any, label: str, *, optional: bool = False) -> int | None:
    if value is None and optional:
        return None
    if type(value) is not int or value < 0:
        raise ValueError(f"{label} must be a nonnegative integer")
    return value


def _finite(value: Any, label: str, *, optional: bool = False) -> float | None:
    if value is None and optional:
        return None
    if type(value) not in (int, float) or not math.isfinite(float(value)):
        raise ValueError(f"{label} must be finite")
    return float(value)


def _team(value: Any, label: str) -> str:
    if (
        type(value) is not str
        or not _SAFE_ID.fullmatch(value)
        or value.upper() != value
    ):
        raise ValueError(f"{label} must be a canonical uppercase team ID")
    return value


def _validate_common(row: CalibrationTrainingRow, schema_version: str) -> None:
    if row.schema_version != schema_version:
        raise ValueError(f"schema_version must be {schema_version}")
    if type(row.game_id) is not str or not _GAME_ID.fullmatch(row.game_id):
        raise ValueError("game_id is invalid")
    if type(row.game_date) is not date or type(row.game_date) is datetime:
        raise ValueError("game_date must be a date")
    first_pitch = _kst(row.scheduled_first_pitch, "scheduled_first_pitch")
    feature_as_of = _kst(row.feature_as_of, "feature_as_of")
    label_as_of = _kst(row.label_as_of, "label_as_of")
    if first_pitch.date() != row.game_date:
        raise ValueError("game_date must match scheduled_first_pitch in KST")
    if feature_as_of >= first_pitch:
        raise ValueError("feature_as_of must be before scheduled_first_pitch")
    if label_as_of < first_pitch:
        raise ValueError("label_as_of must not precede scheduled_first_pitch")
    if (
        type(row.source_sha256) is not tuple
        or not row.source_sha256
        or any(
            type(value) is not str or not _SHA256.fullmatch(value)
            for value in row.source_sha256
        )
        or tuple(sorted(set(row.source_sha256))) != row.source_sha256
    ):
        raise ValueError("source_sha256 must be a sorted nonempty tuple of hashes")
    if (
        type(row.exclusion_reasons) is not tuple
        or any(
            type(value) is not str or not _REASON.fullmatch(value)
            for value in row.exclusion_reasons
        )
        or tuple(sorted(set(row.exclusion_reasons))) != row.exclusion_reasons
    ):
        raise ValueError("exclusion_reasons must be a sorted tuple of reason codes")


class _CalibrationRow:
    def to_dict(self) -> dict[str, Any]:
        return _row_to_dict(self)

    @property
    def eligible(self) -> bool:
        return not self.exclusion_reasons


@dataclass(frozen=True)
class FirstFiveTrainingRow(_CalibrationRow):
    schema_version: str
    game_id: str
    game_date: date
    scheduled_first_pitch: datetime
    source_sha256: tuple[str, ...]
    feature_as_of: datetime
    label_as_of: datetime
    exclusion_reasons: tuple[str, ...]
    team_id: str
    first_five_runs: int | None
    full_game_runs: int | None
    park_id: str | None
    starter_entry_band: str | None

    def __post_init__(self) -> None:
        _validate_common(self, "first-five-training-row.v1")
        _team(self.team_id, "team_id")
        first_five = _nonnegative_int(
            self.first_five_runs, "first_five_runs", optional=True,
        )
        full_game = _nonnegative_int(
            self.full_game_runs, "full_game_runs", optional=True,
        )
        if first_five is not None and full_game is not None and first_five > full_game:
            raise ValueError("first_five_runs cannot exceed full_game_runs")
        if self.park_id is not None and (
            type(self.park_id) is not str
            or not self.park_id.strip()
            or len(self.park_id) > 128
        ):
            raise ValueError("park_id must be bounded text when observed")
        if self.starter_entry_band is not None and (
            type(self.starter_entry_band) is not str
            or self.starter_entry_band not in {"early", *map(str, range(1, 10))}
        ):
            raise ValueError("starter_entry_band is invalid")
        if self.eligible and (first_five is None or full_game is None):
            raise ValueError("eligible first-five row requires both official run labels")


@dataclass(frozen=True)
class HandoffTrainingRow(_CalibrationRow):
    schema_version: str
    game_id: str
    game_date: date
    scheduled_first_pitch: datetime
    source_sha256: tuple[str, ...]
    feature_as_of: datetime
    label_as_of: datetime
    exclusion_reasons: tuple[str, ...]
    pitching_team_id: str
    starter_outs: int | None
    bridge_outs: int | None
    official_bridge_runs: int | None
    base_bridge_expected_runs: float | None

    def __post_init__(self) -> None:
        _validate_common(self, "handoff-training-row.v1")
        _team(self.pitching_team_id, "pitching_team_id")
        starter_outs = _nonnegative_int(self.starter_outs, "starter_outs", optional=True)
        bridge_outs = _nonnegative_int(self.bridge_outs, "bridge_outs", optional=True)
        _nonnegative_int(
            self.official_bridge_runs, "official_bridge_runs", optional=True,
        )
        base = _finite(
            self.base_bridge_expected_runs,
            "base_bridge_expected_runs",
            optional=True,
        )
        if base is not None and base < 0:
            raise ValueError("base_bridge_expected_runs must be nonnegative")
        if starter_outs is not None and starter_outs >= 15 and self.eligible:
            raise ValueError("eligible handoff row requires starter_outs below 15")
        if starter_outs is not None and bridge_outs is not None:
            expected = min(3, max(0, 15 - starter_outs))
            if bridge_outs != expected:
                raise ValueError("bridge_outs does not match the exact handoff interval")
        if self.eligible and any(
            value is None
            for value in (
                starter_outs,
                bridge_outs,
                self.official_bridge_runs,
                base,
            )
        ):
            raise ValueError("eligible handoff row requires labels and base expectation")


@dataclass(frozen=True)
class ConversionSupportTrainingRow(_CalibrationRow):
    schema_version: str
    game_id: str
    game_date: date
    scheduled_first_pitch: datetime
    source_sha256: tuple[str, ...]
    feature_as_of: datetime
    label_as_of: datetime
    exclusion_reasons: tuple[str, ...]
    batting_team_id: str
    lineup_player_ids: tuple[str, ...]
    top_six_extra_base_hit_density: float | None
    top_six_extra_base_hit_opportunities: int | None
    top_six_connected_pairs: int | None
    top_six_lineup_break_count: int | None
    top_six_adjacency_opportunities: int | None
    ground_ball_double_play_rate: float | None
    ground_ball_double_play_opportunities: int | None
    runner_advancement_rate: float | None
    runner_advancement_opportunities: int | None
    visual_players: int | None
    lineup_size: int | None
    effective_plate_appearances: int | None

    def __post_init__(self) -> None:
        _validate_common(self, "conversion-support-training-row.v1")
        _team(self.batting_team_id, "batting_team_id")
        if (
            type(self.lineup_player_ids) is not tuple
            or any(
                type(value) is not str or not _SAFE_ID.fullmatch(value)
                for value in self.lineup_player_ids
            )
            or len(set(self.lineup_player_ids)) != len(self.lineup_player_ids)
        ):
            raise ValueError("lineup_player_ids must be a tuple of unique stable IDs")
        if self.lineup_player_ids and len(self.lineup_player_ids) != 9:
            raise ValueError("historical lineup must contain exactly nine batters")
        rates = (
            (self.top_six_extra_base_hit_density, "top_six_extra_base_hit_density"),
            (self.ground_ball_double_play_rate, "ground_ball_double_play_rate"),
            (self.runner_advancement_rate, "runner_advancement_rate"),
        )
        for value, label in rates:
            parsed = _finite(value, label, optional=True)
            if parsed is not None and not 0 <= parsed <= 1:
                raise ValueError(f"{label} must be between zero and one")
        count_fields = (
            "top_six_extra_base_hit_opportunities",
            "top_six_connected_pairs",
            "top_six_lineup_break_count",
            "top_six_adjacency_opportunities",
            "ground_ball_double_play_opportunities",
            "runner_advancement_opportunities",
            "visual_players",
            "lineup_size",
            "effective_plate_appearances",
        )
        for name in count_fields:
            _nonnegative_int(getattr(self, name), name, optional=True)
        if self.lineup_size is not None and self.lineup_size != 9:
            raise ValueError("lineup_size must be nine when observed")
        if (
            self.visual_players is not None
            and self.lineup_size is not None
            and self.visual_players > self.lineup_size
        ):
            raise ValueError("visual_players cannot exceed lineup_size")
        required = (
            self.top_six_extra_base_hit_density,
            self.top_six_extra_base_hit_opportunities,
            self.top_six_connected_pairs,
            self.top_six_lineup_break_count,
            self.top_six_adjacency_opportunities,
            self.ground_ball_double_play_rate,
            self.ground_ball_double_play_opportunities,
            self.runner_advancement_rate,
            self.runner_advancement_opportunities,
            self.visual_players,
            self.lineup_size,
            self.effective_plate_appearances,
        )
        if self.eligible and (len(self.lineup_player_ids) != 9 or any(value is None for value in required)):
            raise ValueError("eligible conversion row requires complete source-backed evidence")


CalibrationTrainingRow = (
    FirstFiveTrainingRow | HandoffTrainingRow | ConversionSupportTrainingRow
)


def _row_to_dict(row: CalibrationTrainingRow) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for field in fields(row):
        value = getattr(row, field.name)
        if type(value) is date:
            value = value.isoformat()
        elif type(value) is datetime:
            value = value.isoformat()
        elif type(value) is tuple:
            value = list(value)
        result[field.name] = value
    return result


def _parse_date(value: Any, label: str) -> date:
    if type(value) is date and type(value) is not datetime:
        return value
    if type(value) is not str:
        raise ValueError(f"{label} must be an ISO date")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as error:
        raise ValueError(f"{label} must be an ISO date") from error
    if parsed.isoformat() != value:
        raise ValueError(f"{label} must be an ISO date")
    return parsed


def _parse_timestamp(value: Any, label: str) -> datetime:
    if type(value) is datetime:
        return _kst(value, label)
    if type(value) is not str:
        raise ValueError(f"{label} must be an aware KST timestamp")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as error:
        raise ValueError(f"{label} must be an aware KST timestamp") from error
    return _kst(parsed, label)


def calibration_row_from_dict(value: Any) -> CalibrationTrainingRow:
    if type(value) is not dict:
        raise ValueError("calibration row must be an object")
    schema_version = value.get("schema_version")
    row_types: dict[str, type[CalibrationTrainingRow]] = {
        "first-five-training-row.v1": FirstFiveTrainingRow,
        "handoff-training-row.v1": HandoffTrainingRow,
        "conversion-support-training-row.v1": ConversionSupportTrainingRow,
    }
    row_type = row_types.get(schema_version)
    if row_type is None:
        raise ValueError("calibration row schema_version is invalid")
    expected = {field.name for field in fields(row_type)}
    if set(value) != expected:
        raise ValueError("calibration row fields are invalid")
    parsed = dict(value)
    parsed["game_date"] = _parse_date(parsed["game_date"], "game_date")
    parsed["scheduled_first_pitch"] = _parse_timestamp(
        parsed["scheduled_first_pitch"], "scheduled_first_pitch",
    )
    parsed["feature_as_of"] = _parse_timestamp(parsed["feature_as_of"], "feature_as_of")
    parsed["label_as_of"] = _parse_timestamp(parsed["label_as_of"], "label_as_of")
    for name in ("source_sha256", "exclusion_reasons"):
        if type(parsed[name]) is not list:
            raise ValueError(f"{name} must be a list")
        parsed[name] = tuple(parsed[name])
    if row_type is ConversionSupportTrainingRow:
        if type(parsed["lineup_player_ids"]) is not list:
            raise ValueError("lineup_player_ids must be a list")
        parsed["lineup_player_ids"] = tuple(parsed["lineup_player_ids"])
    return row_type(**parsed)


@dataclass(frozen=True)
class VerifiedTrainingPointer:
    pointer_path: Path
    generation_id: str
    manifest_hash: str
    generation_path: Path
    manifest: Mapping[str, Any]


_V3_MANIFEST_FIELDS = {
    "schema_version", "logical_schema_version", "logical_schema_hash",
    "feature_schema_hash", "physical_schema_hash", "file_schema_hashes",
    "parquet_writer", "builder_commit", "generation_id",
    "canonical_training_hash", "row_counts", "ledger_counts",
    "reference_through_2025", "min_game_date", "max_game_date",
    "source_hashes", "file_hashes", "file_row_groups", "excluded_counts",
    "unavailable_counts", "label_availability_quality_counts",
}


def resolve_training_pointer(pointer_path: str | os.PathLike[str]) -> VerifiedTrainingPointer:
    path = Path(pointer_path)
    if path.name != CALIBRATION_CURRENT:
        raise ValueError("training pointer must be the lowercase current JSON pointer")
    pointer, pointer_bytes = _read_json(path, "training current pointer")
    if set(pointer) != {"generation_id", "manifest_hash"}:
        raise ValueError("training current pointer fields are invalid")
    generation_id = pointer["generation_id"]
    manifest_hash = pointer["manifest_hash"]
    if type(generation_id) is not str or not _GENERATION_ID.fullmatch(generation_id):
        raise ValueError("training pointer generation_id is invalid")
    if type(manifest_hash) is not str or not _SHA256.fullmatch(manifest_hash):
        raise ValueError("training pointer manifest_hash is invalid")
    if pointer_bytes != _canonical_bytes(pointer) + b"\n":
        raise ValueError("training current pointer must use canonical JSON")
    generation_path = path.parent / "generations" / generation_id
    if generation_path.is_symlink() or not generation_path.is_dir():
        raise ValueError("training generation directory is unavailable")
    manifest_path = generation_path / "training-manifest-v3.json"
    manifest, manifest_bytes = _read_json(manifest_path, "training manifest")
    if "sha256:" + hashlib.sha256(manifest_bytes).hexdigest() != manifest_hash:
        raise ValueError("training manifest hash mismatch")
    if set(manifest) != _V3_MANIFEST_FIELDS:
        raise ValueError("training manifest fields are invalid")
    if manifest_bytes != _canonical_bytes(manifest) + b"\n":
        raise ValueError("training manifest must use canonical JSON")
    if manifest.get("generation_id") != generation_id:
        raise ValueError("training manifest generation_id mismatch")
    if manifest.get("logical_schema_version") != "3.0":
        raise ValueError("training pointer does not name a logical v3 generation")
    if not _SHA256.fullmatch(str(manifest.get("logical_schema_hash"))):
        raise ValueError("training manifest logical_schema_hash is invalid")
    source_hashes = manifest.get("source_hashes")
    if (
        type(source_hashes) is not list
        or not source_hashes
        or source_hashes != sorted(set(source_hashes))
        or any(type(value) is not str or not _SHA256.fullmatch(value) for value in source_hashes)
    ):
        raise ValueError("training manifest source_hashes are invalid")
    file_hashes = manifest.get("file_hashes")
    if type(file_hashes) is not dict or not file_hashes:
        raise ValueError("training manifest file_hashes are invalid")
    for filename, digest in file_hashes.items():
        if (
            type(filename) is not str
            or Path(filename).name != filename
            or type(digest) is not str
            or not _SHA256.fullmatch(digest)
        ):
            raise ValueError("training manifest file hash entry is invalid")
        file_path = generation_path / filename
        if file_path.is_symlink() or not file_path.is_file() or _file_sha256(file_path) != digest:
            raise ValueError(f"training generation file hash mismatch: {filename}")
    return VerifiedTrainingPointer(
        path,
        generation_id,
        manifest_hash,
        generation_path,
        MappingProxyType(dict(manifest)),
    )


@dataclass(frozen=True)
class CalibrationGeneration:
    source_generation_id: str
    source_manifest_hash: str
    source_logical_schema_hash: str
    base_dataset: TrainingDataset | None
    first_five_rows: tuple[FirstFiveTrainingRow, ...]
    handoff_rows: tuple[HandoffTrainingRow, ...]
    conversion_rows: tuple[ConversionSupportTrainingRow, ...]
    verified_source_sha256: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if (
            type(self.source_generation_id) is not str
            or not _GENERATION_ID.fullmatch(self.source_generation_id)
        ):
            raise ValueError("source_generation_id is invalid")
        for value, label in (
            (self.source_manifest_hash, "source_manifest_hash"),
            (self.source_logical_schema_hash, "source_logical_schema_hash"),
        ):
            if type(value) is not str or not _SHA256.fullmatch(value):
                raise ValueError(f"{label} is invalid")
        if (
            type(self.verified_source_sha256) is not tuple
            or any(
                type(value) is not str or not _SHA256.fullmatch(value)
                for value in self.verified_source_sha256
            )
            or tuple(sorted(set(self.verified_source_sha256)))
            != self.verified_source_sha256
        ):
            raise ValueError("verified_source_sha256 is invalid")
        if self.base_dataset is not None and type(self.base_dataset) is not TrainingDataset:
            raise ValueError("base_dataset must be a TrainingDataset when present")
        for rows, row_type, label in (
            (self.first_five_rows, FirstFiveTrainingRow, "first_five_rows"),
            (self.handoff_rows, HandoffTrainingRow, "handoff_rows"),
            (self.conversion_rows, ConversionSupportTrainingRow, "conversion_rows"),
        ):
            if (
                type(rows) is not tuple
                or any(type(row) is not row_type for row in rows)
                or rows != tuple(sorted(rows, key=_row_sort_key))
            ):
                raise ValueError(f"{label} must be a sorted tuple of strict rows")

    @property
    def all_rows(self) -> tuple[CalibrationTrainingRow, ...]:
        return (*self.first_five_rows, *self.handoff_rows, *self.conversion_rows)


def _strict_count_items(
    value: Any,
    label: str,
    *,
    key_pattern: re.Pattern[str] | None,
) -> bool:
    if type(value) is not tuple:
        return False
    keys: list[str] = []
    for item in value:
        if type(item) is not tuple or len(item) != 2:
            return False
        key, count = item
        if (
            type(key) is not str
            or not _SAFE_ID.fullmatch(key)
            or (key_pattern is not None and not key_pattern.fullmatch(key))
            or type(count) is not int
            or count <= 0
        ):
            return False
        keys.append(key)
    return keys == sorted(set(keys))


@dataclass(frozen=True)
class CalibrationCohort:
    schema_version: str
    training_start: date
    training_end: date
    initial_validation_start: date
    initial_validation_end: date
    training_rows: tuple[CalibrationTrainingRow, ...]
    initial_validation_rows: tuple[CalibrationTrainingRow, ...]
    excluded_rows: tuple[CalibrationTrainingRow, ...]
    partition_exclusion_items: tuple[tuple[str, int], ...]

    def __post_init__(self) -> None:
        if self.schema_version != "calibration-cohort.v1":
            raise ValueError("CalibrationCohort schema_version is invalid")
        if (
            (self.training_start, self.training_end) != INITIAL_TRAINING_WINDOW
            or (self.initial_validation_start, self.initial_validation_end)
            != INITIAL_VALIDATION_WINDOW
        ):
            raise ValueError("CalibrationCohort requires the hard date boundaries")
        row_types = (
            FirstFiveTrainingRow,
            HandoffTrainingRow,
            ConversionSupportTrainingRow,
        )
        for rows, label in (
            (self.training_rows, "training_rows"),
            (self.initial_validation_rows, "initial_validation_rows"),
            (self.excluded_rows, "excluded_rows"),
        ):
            if (
                type(rows) is not tuple
                or any(type(row) not in row_types for row in rows)
                or rows != tuple(sorted(rows, key=_row_sort_key))
            ):
                raise ValueError(f"{label} must be a sorted tuple of strict rows")
        if any(
            row.exclusion_reasons
            or not self.training_start <= row.game_date <= self.training_end
            for row in self.training_rows
        ):
            raise ValueError("CalibrationCohort training_rows violate eligibility")
        if any(
            row.exclusion_reasons
            or not self.initial_validation_start
            <= row.game_date
            <= self.initial_validation_end
            for row in self.initial_validation_rows
        ):
            raise ValueError(
                "CalibrationCohort initial_validation_rows violate eligibility"
            )
        if any(
            not row.exclusion_reasons
            and (
                self.training_start <= row.game_date <= self.training_end
                or self.initial_validation_start
                <= row.game_date
                <= self.initial_validation_end
            )
            for row in self.excluded_rows
        ):
            raise ValueError("CalibrationCohort excluded_rows contain an eligible row")
        if not _strict_count_items(
            self.partition_exclusion_items,
            "partition_exclusion_items",
            key_pattern=_REASON,
        ):
            raise ValueError("CalibrationCohort partition_exclusion_items are invalid")

    @property
    def partition_exclusions(self) -> dict[str, int]:
        return dict(self.partition_exclusion_items)


def _row_sort_key(row: CalibrationTrainingRow) -> tuple[Any, ...]:
    team_id = getattr(row, "team_id", None)
    if team_id is None:
        team_id = getattr(row, "pitching_team_id", None)
    if team_id is None:
        team_id = getattr(row, "batting_team_id")
    return (row.game_date, row.scheduled_first_pitch, row.game_id, row.schema_version, team_id)


def build_calibration_cohort(
    generation: CalibrationGeneration,
    *,
    training_window: tuple[date, date] = INITIAL_TRAINING_WINDOW,
    initial_validation: tuple[date, date] = INITIAL_VALIDATION_WINDOW,
) -> CalibrationCohort:
    if training_window != INITIAL_TRAINING_WINDOW:
        raise ValueError("calibration requires the hard initial training window")
    if initial_validation != INITIAL_VALIDATION_WINDOW:
        raise ValueError("calibration requires the hard initial validation window")
    training: list[CalibrationTrainingRow] = []
    validation: list[CalibrationTrainingRow] = []
    excluded: list[CalibrationTrainingRow] = []
    partition_exclusions: Counter[str] = Counter()
    for row in sorted(generation.all_rows, key=_row_sort_key):
        if row.exclusion_reasons:
            excluded.append(row)
            continue
        if training_window[0] <= row.game_date <= training_window[1]:
            training.append(row)
        elif initial_validation[0] <= row.game_date <= initial_validation[1]:
            validation.append(row)
        else:
            excluded.append(row)
            partition_exclusions["outside_calibration_partitions"] += 1
    return CalibrationCohort(
        "calibration-cohort.v1",
        *training_window,
        *initial_validation,
        tuple(training),
        tuple(validation),
        tuple(excluded),
        tuple(sorted(partition_exclusions.items())),
    )


@dataclass(frozen=True)
class CalibrationCoverage:
    schema_version: str
    first_five_rows: int
    handoff_rows: int
    conversion_rows: int
    eligible_items: tuple[tuple[str, int], ...]
    exclusion_items: tuple[tuple[str, int], ...]
    by_date_block_items: tuple[tuple[str, int], ...]
    by_team_items: tuple[tuple[str, int], ...]
    excluded_by_component_items: tuple[tuple[str, int], ...]
    excluded_by_date_block_items: tuple[tuple[str, int], ...]
    excluded_by_team_items: tuple[tuple[str, int], ...]
    family_status_items: tuple[tuple[str, str], ...]
    source_sha256: tuple[str, ...]
    logical_schema_hash: str

    def __post_init__(self) -> None:
        if self.schema_version != "calibration-coverage.v1":
            raise ValueError("CalibrationCoverage schema_version is invalid")
        for value, label in (
            (self.first_five_rows, "first_five_rows"),
            (self.handoff_rows, "handoff_rows"),
            (self.conversion_rows, "conversion_rows"),
        ):
            if type(value) is not int or value < 0:
                raise ValueError(f"CalibrationCoverage {label} is invalid")
        for items, label, pattern in (
            (self.eligible_items, "eligible_items", None),
            (self.exclusion_items, "exclusion_items", _REASON),
            (self.by_date_block_items, "by_date_block_items", None),
            (self.by_team_items, "by_team_items", None),
            (self.excluded_by_component_items, "excluded_by_component_items", None),
            (self.excluded_by_date_block_items, "excluded_by_date_block_items", None),
            (self.excluded_by_team_items, "excluded_by_team_items", None),
        ):
            if not _strict_count_items(items, label, key_pattern=pattern):
                raise ValueError(f"CalibrationCoverage {label} are invalid")
        eligible = dict(self.eligible_items)
        expected_counts = {
            "first_five": self.first_five_rows,
            "handoff": self.handoff_rows,
            "run_conversion": self.conversion_rows,
        }
        if any(eligible.get(key, 0) != value for key, value in expected_counts.items()):
            raise ValueError("CalibrationCoverage eligible counts are inconsistent")
        if set(eligible) - set(expected_counts):
            raise ValueError("CalibrationCoverage eligible component is invalid")
        if (
            type(self.family_status_items) is not tuple
            or self.family_status_items
            != tuple(sorted(self.family_status_items))
            or len({key for key, _value in self.family_status_items})
            != len(self.family_status_items)
        ):
            raise ValueError("CalibrationCoverage family_status_items are invalid")
        statuses = dict(self.family_status_items)
        if set(statuses) != set(expected_counts) or any(
            status != ("ready" if expected_counts[family] else "deferred")
            for family, status in statuses.items()
        ):
            raise ValueError("CalibrationCoverage family_status_items are inconsistent")
        if (
            type(self.source_sha256) is not tuple
            or self.source_sha256 != tuple(sorted(set(self.source_sha256)))
            or any(
                type(value) is not str or not _SHA256.fullmatch(value)
                for value in self.source_sha256
            )
        ):
            raise ValueError("CalibrationCoverage source_sha256 is invalid")
        if self.logical_schema_hash != CALIBRATION_LOGICAL_SCHEMA_HASH:
            raise ValueError("CalibrationCoverage logical_schema_hash is invalid")

    @property
    def eligible(self) -> dict[str, int]:
        return dict(self.eligible_items)

    @property
    def exclusions(self) -> dict[str, int]:
        return dict(self.exclusion_items)

    @property
    def by_date_block(self) -> dict[str, int]:
        return dict(self.by_date_block_items)

    @property
    def by_team(self) -> dict[str, int]:
        return dict(self.by_team_items)

    @property
    def excluded_by_component(self) -> dict[str, int]:
        return dict(self.excluded_by_component_items)

    @property
    def excluded_by_date_block(self) -> dict[str, int]:
        return dict(self.excluded_by_date_block_items)

    @property
    def excluded_by_team(self) -> dict[str, int]:
        return dict(self.excluded_by_team_items)

    @property
    def family_statuses(self) -> dict[str, str]:
        return dict(self.family_status_items)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "first_five_rows": self.first_five_rows,
            "handoff_rows": self.handoff_rows,
            "conversion_rows": self.conversion_rows,
            "eligible": self.eligible,
            "exclusions": self.exclusions,
            "by_date_block": self.by_date_block,
            "by_team": self.by_team,
            "excluded_by_component": self.excluded_by_component,
            "excluded_by_date_block": self.excluded_by_date_block,
            "excluded_by_team": self.excluded_by_team,
            "family_statuses": self.family_statuses,
            "source_sha256": list(self.source_sha256),
            "logical_schema_hash": self.logical_schema_hash,
        }


def _component(row: CalibrationTrainingRow) -> str:
    if type(row) is FirstFiveTrainingRow:
        return "first_five"
    if type(row) is HandoffTrainingRow:
        return "handoff"
    return "run_conversion"


def _row_team(row: CalibrationTrainingRow) -> str:
    if type(row) is FirstFiveTrainingRow:
        return row.team_id
    if type(row) is HandoffTrainingRow:
        return row.pitching_team_id
    return row.batting_team_id


_LOGICAL_CONTRACT = {
    row_type.__name__: [(field.name, str(field.type)) for field in fields(row_type)]
    for row_type in (
        FirstFiveTrainingRow,
        HandoffTrainingRow,
        ConversionSupportTrainingRow,
    )
}
CALIBRATION_LOGICAL_SCHEMA_HASH = canonical_json_hash({
    "logical_schema_version": CALIBRATION_LOGICAL_SCHEMA_VERSION,
    "rows": _LOGICAL_CONTRACT,
})


def inspect_calibration_coverage(
    value: CalibrationGeneration | CalibrationCohort,
) -> CalibrationCoverage:
    cohort = value if type(value) is CalibrationCohort else build_calibration_cohort(value)
    eligible_rows = (*cohort.training_rows, *cohort.initial_validation_rows)
    eligible = Counter(_component(row) for row in eligible_rows)
    exclusions: Counter[str] = Counter(cohort.partition_exclusions)
    by_date_block: Counter[str] = Counter()
    by_team: Counter[str] = Counter()
    excluded_by_component: Counter[str] = Counter()
    excluded_by_date_block: Counter[str] = Counter()
    excluded_by_team: Counter[str] = Counter()
    for block, rows in (
        ("training", cohort.training_rows),
        ("initial_validation", cohort.initial_validation_rows),
    ):
        for row in rows:
            component = _component(row)
            by_date_block[f"{block}:{component}"] += 1
            by_team[f"{component}:{_row_team(row)}"] += 1
    for row in cohort.excluded_rows:
        exclusions.update(row.exclusion_reasons)
        component = _component(row)
        excluded_by_component[component] += 1
        excluded_by_team[f"{component}:{_row_team(row)}"] += 1
        if INITIAL_TRAINING_WINDOW[0] <= row.game_date <= INITIAL_TRAINING_WINDOW[1]:
            block = "training"
        elif INITIAL_VALIDATION_WINDOW[0] <= row.game_date <= INITIAL_VALIDATION_WINDOW[1]:
            block = "initial_validation"
        else:
            block = "outside"
        excluded_by_date_block[f"{block}:{component}"] += 1
    sources = tuple(sorted({value for row in (*eligible_rows, *cohort.excluded_rows) for value in row.source_sha256}))
    statuses = {
        component: "ready" if eligible.get(component, 0) else "deferred"
        for component in ("first_five", "handoff", "run_conversion")
    }
    return CalibrationCoverage(
        "calibration-coverage.v1",
        eligible.get("first_five", 0),
        eligible.get("handoff", 0),
        eligible.get("run_conversion", 0),
        tuple(sorted(eligible.items())),
        tuple(sorted(exclusions.items())),
        tuple(sorted(by_date_block.items())),
        tuple(sorted(by_team.items())),
        tuple(sorted(excluded_by_component.items())),
        tuple(sorted(excluded_by_date_block.items())),
        tuple(sorted(excluded_by_team.items())),
        tuple(sorted(statuses.items())),
        sources,
        CALIBRATION_LOGICAL_SCHEMA_HASH,
    )


def build_calibration_generation(
    *,
    source_dataset: TrainingDataset,
    games: Iterable[NormalizedHistoricalGame],
    source_pointer: VerifiedTrainingPointer,
    verified_source_sha256: tuple[str, ...],
    handoff_labels: Mapping[str, Sequence[NormalizedHandoffLabel]] | None = None,
    base_bridge_expectations: Mapping[tuple[str, str], tuple[float, datetime, tuple[str, ...]]] | None = None,
    historical_lineups: Mapping[tuple[str, str], tuple[tuple[str, ...], datetime, tuple[str, ...]]] | None = None,
) -> CalibrationGeneration:
    def in_calibration_partition(game_date: date) -> bool:
        return (
            INITIAL_TRAINING_WINDOW[0] <= game_date <= INITIAL_TRAINING_WINDOW[1]
            or INITIAL_VALIDATION_WINDOW[0] <= game_date <= INITIAL_VALIDATION_WINDOW[1]
        )

    source_dataset = source_dataset.with_rows(
        row for row in source_dataset.all_rows if in_calibration_partition(row.game_date)
    )
    verified = tuple(sorted(set(verified_source_sha256)))
    base_sources = {
        value
        for item in source_dataset.source_hash_ledger
        for value in item.source_hashes
    } | {value for row in source_dataset.all_rows for value in row.source_hashes}
    if not base_sources.issubset(set(verified)):
        raise ValueError("rebuilt training rows contain an unverified source hash")
    games_by_id = {
        game.game_id: game
        for game in games
        if in_calibration_partition(game.game_date)
    }
    team_rows = {
        (row.game_id, row.team_id, row.segment_id): row
        for row in source_dataset.team_game_segments
    }
    bullpen_rows = {
        (row.game_id, row.team_id): row for row in source_dataset.bullpen_segments
    }
    first_five_rows: list[FirstFiveTrainingRow] = []
    for game_id, game in sorted(games_by_id.items()):
        for team_id in (game.away_team_id, game.home_team_id):
            first = team_rows.get((game_id, team_id, "first_five"))
            full = team_rows.get((game_id, team_id, "full_game"))
            if first is None or full is None:
                continue
            first_five_rows.append(FirstFiveTrainingRow(
                "first-five-training-row.v1",
                game_id,
                game.game_date,
                game.scheduled_first_pitch,
                tuple(sorted(set(first.source_hashes) | set(full.source_hashes))),
                min(first.feature_as_of, full.feature_as_of),
                game.label_available_at,
                (),
                team_id,
                first.labels.runs,
                full.labels.runs,
                None,
                None,
            ))

    handoff_rows: list[HandoffTrainingRow] = []
    handoff_labels = handoff_labels or {}
    base_bridge_expectations = base_bridge_expectations or {}
    labels_by_side = {
        (game_id, label.team_id): label
        for game_id, labels in handoff_labels.items()
        for label in labels
    }
    for game_id, labels in handoff_labels.items():
        if game_id not in games_by_id:
            raise ValueError("handoff label game is absent from rebuilt source games")
        if len({label.team_id for label in labels}) != len(labels):
            raise ValueError("handoff labels contain a duplicate pitching side")
    for game_id, game in sorted(games_by_id.items()):
        for starter in sorted(
            (pitcher for pitcher in game.pitchers if pitcher.starter),
            key=lambda pitcher: pitcher.team_id,
        ):
            if starter.outs >= 15:
                continue
            label = labels_by_side.get((game_id, starter.team_id))
            if label is None:
                bullpen = bullpen_rows.get((game_id, starter.team_id))
                if bullpen is None:
                    continue
                handoff_rows.append(HandoffTrainingRow(
                    "handoff-training-row.v1",
                    game_id,
                    game.game_date,
                    game.scheduled_first_pitch,
                    tuple(sorted(set(game.source_hashes) | set(bullpen.source_hashes))),
                    bullpen.feature_as_of,
                    game.label_available_at,
                    ("missing_handoff_relay_interval",),
                    starter.team_id,
                    starter.outs,
                    None,
                    None,
                    None,
                ))
                continue
            if label.starter_outs != starter.outs:
                raise ValueError("handoff label starter outs disagree with official record")
            bullpen = bullpen_rows.get((game_id, label.team_id))
            if bullpen is None:
                continue
            base = base_bridge_expectations.get((game_id, label.team_id))
            reasons: tuple[str, ...] = () if base is not None else ("missing_base_bridge_expectation",)
            base_value = None if base is None else base[0] * ((15 - label.starter_outs) / 6.0)
            feature_as_of = (
                bullpen.feature_as_of
                if base is None
                else max(bullpen.feature_as_of, base[1])
            )
            source_hashes = set(label.source_sha256) | set(bullpen.source_hashes)
            if base is not None:
                source_hashes.update(base[2])
            handoff_rows.append(HandoffTrainingRow(
                "handoff-training-row.v1",
                game_id,
                game.game_date,
                game.scheduled_first_pitch,
                tuple(sorted(source_hashes)),
                feature_as_of,
                game.label_available_at,
                reasons,
                label.team_id,
                label.starter_outs,
                label.bridge_outs,
                label.official_bridge_runs,
                base_value,
            ))

    conversion_rows: list[ConversionSupportTrainingRow] = []
    historical_lineups = historical_lineups or {}
    for game_id, game in sorted(games_by_id.items()):
        for team_id in (game.away_team_id, game.home_team_id):
            full = team_rows.get((game_id, team_id, "full_game"))
            if full is None:
                continue
            lineup = historical_lineups.get((game_id, team_id))
            if lineup is None:
                lineup_ids: tuple[str, ...] = ()
                feature_as_of = full.feature_as_of
                source_hashes = full.source_hashes
                reasons = ("missing_historical_lineup",)
            else:
                lineup_ids, feature_as_of, lineup_sources = lineup
                source_hashes = tuple(sorted(set(full.source_hashes) | set(lineup_sources)))
                reasons = (
                    "missing_effective_plate_appearances",
                    "missing_ground_ball_double_play",
                    "missing_runner_advancement",
                    "missing_top_six_adjacency",
                    "missing_top_six_xbh",
                    "missing_visual_coverage",
                )
            conversion_rows.append(ConversionSupportTrainingRow(
                "conversion-support-training-row.v1",
                game_id,
                game.game_date,
                game.scheduled_first_pitch,
                source_hashes,
                feature_as_of,
                game.label_available_at,
                reasons,
                team_id,
                lineup_ids,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                9 if lineup is not None else None,
                None,
            ))
    return CalibrationGeneration(
        source_pointer.generation_id,
        source_pointer.manifest_hash,
        str(source_pointer.manifest["logical_schema_hash"]),
        source_dataset,
        tuple(sorted(first_five_rows, key=_row_sort_key)),
        tuple(sorted(handoff_rows, key=_row_sort_key)),
        tuple(sorted(conversion_rows, key=_row_sort_key)),
        verified,
    )


def _common_arrow_fields() -> list[pa.Field]:
    return [
        pa.field("schema_version", pa.string(), nullable=False),
        pa.field("game_id", pa.string(), nullable=False),
        pa.field("game_date", pa.string(), nullable=False),
        pa.field("scheduled_first_pitch", pa.string(), nullable=False),
        pa.field("source_sha256", pa.list_(pa.string()), nullable=False),
        pa.field("feature_as_of", pa.string(), nullable=False),
        pa.field("label_as_of", pa.string(), nullable=False),
        pa.field("exclusion_reasons", pa.list_(pa.string()), nullable=False),
    ]


def _calibration_arrow_schemas() -> dict[str, pa.Schema]:
    common = _common_arrow_fields()
    return {
        "first-five-training": pa.schema([*common,
            pa.field("team_id", pa.string(), nullable=False),
            pa.field("first_five_runs", pa.int64(), nullable=True),
            pa.field("full_game_runs", pa.int64(), nullable=True),
            pa.field("park_id", pa.string(), nullable=True),
            pa.field("starter_entry_band", pa.string(), nullable=True),
        ]),
        "handoff-training": pa.schema([*common,
            pa.field("pitching_team_id", pa.string(), nullable=False),
            pa.field("starter_outs", pa.int64(), nullable=True),
            pa.field("bridge_outs", pa.int64(), nullable=True),
            pa.field("official_bridge_runs", pa.int64(), nullable=True),
            pa.field("base_bridge_expected_runs", pa.float64(), nullable=True),
        ]),
        "conversion-support-training": pa.schema([*common,
            pa.field("batting_team_id", pa.string(), nullable=False),
            pa.field("lineup_player_ids", pa.list_(pa.string()), nullable=False),
            pa.field("top_six_extra_base_hit_density", pa.float64(), nullable=True),
            pa.field("top_six_extra_base_hit_opportunities", pa.int64(), nullable=True),
            pa.field("top_six_connected_pairs", pa.int64(), nullable=True),
            pa.field("top_six_lineup_break_count", pa.int64(), nullable=True),
            pa.field("top_six_adjacency_opportunities", pa.int64(), nullable=True),
            pa.field("ground_ball_double_play_rate", pa.float64(), nullable=True),
            pa.field("ground_ball_double_play_opportunities", pa.int64(), nullable=True),
            pa.field("runner_advancement_rate", pa.float64(), nullable=True),
            pa.field("runner_advancement_opportunities", pa.int64(), nullable=True),
            pa.field("visual_players", pa.int64(), nullable=True),
            pa.field("lineup_size", pa.int64(), nullable=True),
            pa.field("effective_plate_appearances", pa.int64(), nullable=True),
        ]),
    }


def _schema_hash(schema: pa.Schema) -> str:
    return "sha256:" + hashlib.sha256(schema.serialize().to_pybytes()).hexdigest()


def _write_calibration_table(path: Path, rows: Sequence[CalibrationTrainingRow], schema: pa.Schema) -> None:
    table = pa.Table.from_pylist([row.to_dict() for row in rows], schema=schema)
    pq.write_table(
        table,
        path,
        version="2.6",
        compression="zstd",
        use_dictionary=False,
        write_statistics=False,
        data_page_version="1.0",
    )


def _manifest_identity(manifest: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in manifest.items() if key != "generation_id"}


@dataclass(frozen=True)
class CalibrationPublication:
    generation_id: str
    manifest_hash: str
    manifest_path: Path


def publish_calibration_generation(
    generation: CalibrationGeneration,
    output_root: str | os.PathLike[str],
    *,
    builder_revision: str,
) -> CalibrationPublication:
    if generation.base_dataset is None:
        raise ValueError("calibration publication requires freshly rebuilt base rows")
    if type(builder_revision) is not str or not _COMMIT.fullmatch(builder_revision):
        raise ValueError("builder_revision must be a full Git SHA-1")
    row_sources = {
        value for row in generation.all_rows for value in row.source_sha256
    }
    base_sources = {
        value
        for item in generation.base_dataset.source_hash_ledger
        for value in item.source_hashes
    } | {value for row in generation.base_dataset.all_rows for value in row.source_hashes}
    if not (base_sources | row_sources).issubset(set(generation.verified_source_sha256)):
        raise ValueError("calibration generation includes unverified source records")

    root = Path(output_root)
    if root.is_symlink() or (root.exists() and not root.is_dir()):
        raise ValueError("calibration output root must be a directory")
    root.mkdir(parents=True, exist_ok=True)
    generations_root = root / "generations"
    generations_root.mkdir(exist_ok=True)
    schemas = _calibration_arrow_schemas()
    coverage = inspect_calibration_coverage(generation)
    grouped: dict[str, Sequence[CalibrationTrainingRow]] = {
        "first-five-training": generation.first_five_rows,
        "handoff-training": generation.handoff_rows,
        "conversion-support-training": generation.conversion_rows,
    }
    with tempfile.TemporaryDirectory(prefix="calibration-base-") as base_directory:
        base_publication = write_training_dataset(
            generation.base_dataset,
            Path(base_directory),
            builder_commit=builder_revision,
        )
        base_generation = base_publication.manifest_path.parent
        base_manifest, base_manifest_bytes = _read_json(
            base_publication.manifest_path, "rebuilt base training manifest",
        )
        with tempfile.TemporaryDirectory(
            prefix=".calibration-generation-", dir=generations_root,
        ) as stage_name:
            stage = Path(stage_name)
            file_hashes: dict[str, str] = {}
            for filename in sorted(base_manifest["file_hashes"]):
                shutil.copyfile(base_generation / filename, stage / filename)
                file_hashes[filename] = _file_sha256(stage / filename)
            (stage / _BASE_MANIFEST_COPY).write_bytes(base_manifest_bytes)
            file_hashes[_BASE_MANIFEST_COPY] = _file_sha256(stage / _BASE_MANIFEST_COPY)
            for family, filename in _CALIBRATION_FILES.items():
                _write_calibration_table(stage / filename, grouped[family], schemas[family])
                file_hashes[filename] = _file_sha256(stage / filename)
            row_counts = {
                **base_manifest["row_counts"],
                **base_manifest["ledger_counts"],
                **{name: len(grouped[name]) for name in _CALIBRATION_FILES},
            }
            table_schema_hashes = {
                **base_manifest["file_schema_hashes"],
                **{
                    _CALIBRATION_FILES[name]: _schema_hash(schemas[name])
                    for name in _CALIBRATION_FILES
                },
            }
            source_sha256 = sorted(base_sources | row_sources)
            manifest: dict[str, Any] = {
                "schema_version": CALIBRATION_GENERATION_SCHEMA,
                "logical_schema_version": CALIBRATION_LOGICAL_SCHEMA_VERSION,
                "logical_schema_hash": CALIBRATION_LOGICAL_SCHEMA_HASH,
                "builder_revision": builder_revision,
                "generation_id": "",
                "source_generation_id": generation.source_generation_id,
                "source_manifest_hash": generation.source_manifest_hash,
                "source_logical_schema_hash": generation.source_logical_schema_hash,
                "rebuilt_training_generation_id": base_manifest["generation_id"],
                "rebuilt_training_manifest_hash": "sha256:" + hashlib.sha256(base_manifest_bytes).hexdigest(),
                "canonical_training_hash": base_manifest["canonical_training_hash"],
                "date_boundaries": {
                    "training_start": INITIAL_TRAINING_WINDOW[0].isoformat(),
                    "training_end": INITIAL_TRAINING_WINDOW[1].isoformat(),
                    "initial_validation_start": INITIAL_VALIDATION_WINDOW[0].isoformat(),
                    "initial_validation_end": INITIAL_VALIDATION_WINDOW[1].isoformat(),
                },
                "row_counts": dict(sorted(row_counts.items())),
                "table_schema_hashes": dict(sorted(table_schema_hashes.items())),
                "file_hashes": dict(sorted(file_hashes.items())),
                "source_sha256": source_sha256,
                "exclusions": coverage.exclusions,
                "family_statuses": coverage.family_statuses,
                "coverage_hash": canonical_json_hash(coverage.to_dict()),
            }
            manifest["generation_id"] = "g-" + canonical_json_hash(
                _manifest_identity(manifest)
            ).removeprefix("sha256:")
            manifest_bytes = _canonical_bytes(manifest) + b"\n"
            (stage / CALIBRATION_MANIFEST).write_bytes(manifest_bytes)
            generation_id = manifest["generation_id"]
            destination = generations_root / generation_id
            if destination.exists():
                existing = validate_calibration_generation(destination / CALIBRATION_MANIFEST)
                if existing.manifest != manifest:
                    raise FileExistsError("calibration generation ID contains different content")
            else:
                os.replace(stage, destination)
            validated = validate_calibration_generation(destination / CALIBRATION_MANIFEST)
    pointer_value = {
        "generation_id": validated.generation_id,
        "manifest_hash": validated.manifest_hash,
    }
    _write_atomic_json(root / CALIBRATION_CURRENT, pointer_value)
    final = validate_calibration_generation(root / CALIBRATION_CURRENT)
    return CalibrationPublication(final.generation_id, final.manifest_hash, final.manifest_path)


@dataclass(frozen=True)
class ValidatedCalibrationGeneration:
    generation_id: str
    manifest_hash: str
    manifest_path: Path
    manifest: Mapping[str, Any]
    rows: tuple[CalibrationTrainingRow, ...]


def validate_calibration_generation(
    path: str | os.PathLike[str],
) -> ValidatedCalibrationGeneration:
    requested = Path(path)
    if requested.name == CALIBRATION_CURRENT:
        pointer, pointer_bytes = _read_json(requested, "calibration current pointer")
        if set(pointer) != {"generation_id", "manifest_hash"}:
            raise ValueError("calibration current pointer fields are invalid")
        if pointer_bytes != _canonical_bytes(pointer) + b"\n":
            raise ValueError("calibration current pointer must use canonical JSON")
        generation_id = pointer["generation_id"]
        expected_manifest_hash = pointer["manifest_hash"]
        manifest_path = requested.parent / "generations" / str(generation_id) / CALIBRATION_MANIFEST
    else:
        manifest_path = requested
        generation_id = manifest_path.parent.name
        expected_manifest_hash = None
    if type(generation_id) is not str or not _GENERATION_ID.fullmatch(generation_id):
        raise ValueError("calibration generation_id is invalid")
    manifest, manifest_bytes = _read_json(manifest_path, "calibration manifest")
    manifest_hash = "sha256:" + hashlib.sha256(manifest_bytes).hexdigest()
    if expected_manifest_hash is not None and manifest_hash != expected_manifest_hash:
        raise ValueError("calibration manifest hash mismatch")
    expected_fields = {
        "schema_version", "logical_schema_version", "logical_schema_hash",
        "builder_revision", "generation_id", "source_generation_id",
        "source_manifest_hash", "source_logical_schema_hash",
        "rebuilt_training_generation_id", "rebuilt_training_manifest_hash",
        "canonical_training_hash", "date_boundaries", "row_counts",
        "table_schema_hashes", "file_hashes", "source_sha256", "exclusions",
        "family_statuses", "coverage_hash",
    }
    if set(manifest) != expected_fields:
        raise ValueError("calibration manifest fields are invalid")
    if manifest_bytes != _canonical_bytes(manifest) + b"\n":
        raise ValueError("calibration manifest must use canonical JSON")
    if (
        manifest["schema_version"] != CALIBRATION_GENERATION_SCHEMA
        or manifest["logical_schema_version"] != CALIBRATION_LOGICAL_SCHEMA_VERSION
        or manifest["logical_schema_hash"] != CALIBRATION_LOGICAL_SCHEMA_HASH
    ):
        raise ValueError("calibration manifest schema is invalid")
    if manifest["generation_id"] != generation_id:
        raise ValueError("calibration manifest generation_id mismatch")
    if "g-" + canonical_json_hash(_manifest_identity(manifest)).removeprefix("sha256:") != generation_id:
        raise ValueError("calibration generation content hash mismatch")
    if not _COMMIT.fullmatch(str(manifest["builder_revision"])):
        raise ValueError("calibration builder_revision is invalid")
    if not _GENERATION_ID.fullmatch(str(manifest["source_generation_id"])):
        raise ValueError("calibration source_generation_id is invalid")
    for name in (
        "source_manifest_hash", "source_logical_schema_hash",
        "rebuilt_training_manifest_hash", "canonical_training_hash",
        "coverage_hash",
    ):
        if not _SHA256.fullmatch(str(manifest[name])):
            raise ValueError(f"calibration {name} is invalid")
    expected_boundaries = {
        "training_start": INITIAL_TRAINING_WINDOW[0].isoformat(),
        "training_end": INITIAL_TRAINING_WINDOW[1].isoformat(),
        "initial_validation_start": INITIAL_VALIDATION_WINDOW[0].isoformat(),
        "initial_validation_end": INITIAL_VALIDATION_WINDOW[1].isoformat(),
    }
    if manifest["date_boundaries"] != expected_boundaries:
        raise ValueError("calibration date boundaries are invalid")
    file_hashes = manifest["file_hashes"]
    if (
        type(file_hashes) is not dict
        or not {*_CALIBRATION_FILES.values(), _BASE_MANIFEST_COPY}.issubset(file_hashes)
    ):
        raise ValueError("calibration file_hashes are invalid")
    generation_path = manifest_path.parent
    for filename, digest in file_hashes.items():
        file_path = generation_path / filename
        if (
            Path(filename).name != filename
            or type(digest) is not str
            or not _SHA256.fullmatch(digest)
            or file_path.is_symlink()
            or not file_path.is_file()
            or _file_sha256(file_path) != digest
        ):
            raise ValueError(f"calibration file hash mismatch: {filename}")
    base_manifest, base_bytes = _read_json(
        generation_path / _BASE_MANIFEST_COPY, "base training manifest",
    )
    if "sha256:" + hashlib.sha256(base_bytes).hexdigest() != manifest["rebuilt_training_manifest_hash"]:
        raise ValueError("rebuilt base manifest hash mismatch")
    if base_manifest.get("generation_id") != manifest["rebuilt_training_generation_id"]:
        raise ValueError("rebuilt base generation_id mismatch")
    if base_manifest.get("canonical_training_hash") != manifest["canonical_training_hash"]:
        raise ValueError("rebuilt base training hash mismatch")
    if set(base_manifest) != _V3_MANIFEST_FIELDS or base_bytes != _canonical_bytes(base_manifest) + b"\n":
        raise ValueError("rebuilt base manifest fields are invalid")
    expected_files = {
        *base_manifest["file_hashes"],
        *_CALIBRATION_FILES.values(),
        _BASE_MANIFEST_COPY,
    }
    if set(file_hashes) != expected_files:
        raise ValueError("calibration file_hashes are invalid")
    for filename, digest in base_manifest.get("file_hashes", {}).items():
        if file_hashes.get(filename) != digest:
            raise ValueError("rebuilt base file hashes do not match calibration generation")
    schemas = _calibration_arrow_schemas()
    expected_schema_hashes = {
        **base_manifest["file_schema_hashes"],
        **{
            _CALIBRATION_FILES[name]: _schema_hash(schemas[name])
            for name in _CALIBRATION_FILES
        },
    }
    if manifest["table_schema_hashes"] != dict(sorted(expected_schema_hashes.items())):
        raise ValueError("calibration table schema hashes are invalid")
    expected_row_counts = {
        **base_manifest["row_counts"],
        **base_manifest["ledger_counts"],
        **{
            family: manifest["row_counts"].get(family)
            for family in _CALIBRATION_FILES
        },
    }
    if (
        type(manifest["row_counts"]) is not dict
        or manifest["row_counts"] != dict(sorted(expected_row_counts.items()))
        or any(type(value) is not int or value < 0 for value in manifest["row_counts"].values())
    ):
        raise ValueError("calibration row_counts are invalid")
    rows: list[CalibrationTrainingRow] = []
    for family, filename in _CALIBRATION_FILES.items():
        if manifest["table_schema_hashes"].get(filename) != _schema_hash(schemas[family]):
            raise ValueError("calibration table schema hash mismatch")
        if pq.read_schema(generation_path / filename) != schemas[family]:
            raise ValueError("calibration physical table schema mismatch")
        table = pq.read_table(generation_path / filename, schema=schemas[family])
        if table.num_rows != manifest["row_counts"].get(family):
            raise ValueError("calibration table row count mismatch")
        rows.extend(calibration_row_from_dict(value) for value in table.to_pylist())
    for filename, expected_count in {
        **base_manifest.get("row_counts", {}),
        **base_manifest.get("ledger_counts", {}),
    }.items():
        parquet_name = f"{filename.replace('_', '-')}-v3.parquet"
        if parquet_name not in base_manifest["file_hashes"]:
            raise ValueError("rebuilt base Parquet mapping is invalid")
        if pq.ParquetFile(generation_path / parquet_name).metadata.num_rows != expected_count:
            raise ValueError("rebuilt base Parquet row count mismatch")
    sources = sorted({
        *base_manifest.get("source_hashes", []),
        *(source for row in rows for source in row.source_sha256),
    })
    if manifest["source_sha256"] != sources:
        raise ValueError("calibration manifest source hashes do not match rows")
    coverage_generation = CalibrationGeneration(
        str(manifest["source_generation_id"]),
        str(manifest["source_manifest_hash"]),
        str(manifest["source_logical_schema_hash"]),
        None,
        tuple(row for row in rows if type(row) is FirstFiveTrainingRow),
        tuple(row for row in rows if type(row) is HandoffTrainingRow),
        tuple(row for row in rows if type(row) is ConversionSupportTrainingRow),
    )
    coverage = inspect_calibration_coverage(coverage_generation)
    if (
        manifest["exclusions"] != coverage.exclusions
        or manifest["family_statuses"] != coverage.family_statuses
        or manifest["coverage_hash"] != canonical_json_hash(coverage.to_dict())
    ):
        raise ValueError("calibration coverage manifest does not match table rows")
    return ValidatedCalibrationGeneration(
        generation_id,
        manifest_hash,
        manifest_path,
        MappingProxyType(dict(manifest)),
        tuple(sorted(rows, key=_row_sort_key)),
    )


def _index_verified_source_cache(root: Path) -> dict[str, tuple[Path, ...]]:
    if root.is_symlink() or not root.is_dir():
        raise ValueError("source cache must be a directory")
    indexed: dict[str, list[Path]] = {}
    count = 0
    for path in sorted(root.rglob("*.json")):
        count += 1
        if count > MAX_SOURCE_FILES:
            raise ValueError("source cache file count exceeds limit")
        if path.is_symlink() or f".{NORMALIZER_REVISION}.json" in path.name:
            continue
        try:
            envelope = read_verified_source_envelope(path)
        except (SourceCacheError, OSError, ValueError):
            continue
        indexed.setdefault(envelope.payload_hash, []).append(path)
    return {key: tuple(value) for key, value in sorted(indexed.items())}


def _rebuilt_source_hashes(dataset: TrainingDataset) -> tuple[str, ...]:
    return tuple(sorted({
        *(value for item in dataset.source_hash_ledger for value in item.source_hashes),
        *(value for row in dataset.all_rows for value in row.source_hashes),
    }))


def _load_handoff_labels(
    source_cache: Path,
    games: Sequence[NormalizedHistoricalGame],
) -> dict[str, tuple[NormalizedHandoffLabel, ...]]:
    cache = SourceSnapshotCache(source_cache)
    result: dict[str, tuple[NormalizedHandoffLabel, ...]] = {}
    for game in games:
        record = cache.read("naver", game.game_date, game.game_id, "record")
        normalized_record = record.normalized[0]
        batting_rows = normalized_record.get("team_batting", ())
        max_inning = max(
            (len(row.get("inning_runs", ())) for row in batting_rows if isinstance(row, Mapping)),
            default=0,
        )
        relay_rows: list[tuple[Mapping[str, Any], str]] = []
        for inning in range(1, max_inning + 1):
            page = cache.read(
                "naver", game.game_date, game.game_id,
                f"relay-inning-{inning:02d}",
            )
            relay_rows.extend(
                (row, page.payload_hash)
                for row in page.normalized
                if isinstance(row, Mapping) and "game_id" in row
            )
        result[game.game_id] = _handoff_labels_from_cache(
            game.game_id,
            game.away_team_id,
            game.home_team_id,
            game.pitchers,
            _deduplicate_terminal_states(relay_rows),
        )
    return result


def _load_historical_lineups(
    source_cache: Path,
    games: Sequence[NormalizedHistoricalGame],
) -> tuple[
    dict[tuple[str, str], tuple[tuple[str, ...], datetime, tuple[str, ...]]],
    tuple[str, ...],
]:
    cache = SourceSnapshotCache(source_cache)
    result: dict[tuple[str, str], tuple[tuple[str, ...], datetime, tuple[str, ...]]] = {}
    sources: set[str] = set()
    for game in games:
        if not cache.exists("naver", game.game_date, game.game_id, "lineup"):
            continue
        try:
            envelope = cache.read("naver", game.game_date, game.game_id, "lineup")
        except SourceCacheError:
            continue
        if envelope.normalized_hash is None or envelope.fetched_at >= game.scheduled_first_pitch:
            continue
        by_team: dict[str, list[tuple[int, str]]] = {game.away_team_id: [], game.home_team_id: []}
        valid = True
        for row in envelope.normalized:
            if not isinstance(row, Mapping):
                valid = False
                break
            order = row.get("batting_order")
            team_id = row.get("team_id")
            player_id = row.get("source_player_id")
            if order is None:
                continue
            if team_id not in by_team or type(order) is not int or not 1 <= order <= 9 or type(player_id) is not str:
                valid = False
                break
            by_team[team_id].append((order, player_id))
        if not valid:
            continue
        for team_id, rows in by_team.items():
            if sorted(order for order, _ in rows) != list(range(1, 10)):
                continue
            player_ids = tuple(player_id for _, player_id in sorted(rows))
            result[(game.game_id, team_id)] = (
                player_ids, envelope.fetched_at, (envelope.payload_hash,),
            )
            sources.add(envelope.payload_hash)
    return result, tuple(sorted(sources))


def _load_frozen_bridge_expectations(
    frozen_root: Path,
    games: Sequence[NormalizedHistoricalGame],
) -> tuple[
    dict[tuple[str, str], tuple[float, datetime, tuple[str, ...]]],
    tuple[str, ...],
]:
    """Read only identity-matched pre-first-pitch bridge means from frozen artifacts."""

    games_by_id = {game.game_id: game for game in games}
    selected: dict[
        tuple[str, str], tuple[float, datetime, tuple[str, ...]]
    ] = {}
    file_count = 0
    for path in sorted(frozen_root.rglob("*.json")):
        file_count += 1
        if file_count > MAX_SOURCE_FILES:
            raise ValueError("frozen pregame file count exceeds limit")
        if path.is_symlink() or not path.is_file():
            continue
        try:
            raw, raw_bytes = _read_json(path, "frozen pregame artifact")
        except (OSError, ValueError):
            continue
        game = games_by_id.get(raw.get("game_id"))
        if game is None:
            continue
        try:
            scheduled = _parse_timestamp(
                raw.get("scheduled_first_pitch"), "scheduled_first_pitch",
            )
            generated_at = _parse_timestamp(raw.get("generated_at"), "generated_at")
        except ValueError:
            continue
        if scheduled != game.scheduled_first_pitch or generated_at >= scheduled:
            continue
        identity = raw.get("identity_lock")
        if not isinstance(identity, Mapping) or (
            identity.get("game_date") != game.game_date.isoformat()
            or identity.get("away_team_id") != game.away_team_id
            or identity.get("home_team_id") != game.home_team_id
        ):
            continue
        baseball = raw.get("baseball_input")
        if not isinstance(baseball, Mapping) or (
            baseball.get("away_team") != game.away_team_id
            or baseball.get("home_team") != game.home_team_id
        ):
            continue
        bullpens = baseball.get("bullpen")
        if not isinstance(bullpens, Mapping):
            continue
        source_hash = "sha256:" + hashlib.sha256(raw_bytes).hexdigest()
        for side, team_id in (
            ("away", game.away_team_id),
            ("home", game.home_team_id),
        ):
            bullpen = bullpens.get(side)
            if not isinstance(bullpen, Mapping):
                continue
            try:
                bridge_runs = _finite(bullpen.get("bridge_runs"), "bridge_runs")
            except ValueError:
                continue
            assert bridge_runs is not None
            if bridge_runs < 0:
                continue
            key = (game.game_id, team_id)
            candidate = (bridge_runs, generated_at, (source_hash,))
            existing = selected.get(key)
            if existing is not None and existing[1] == generated_at and existing != candidate:
                raise ValueError("conflicting frozen bridge artifacts share one timestamp")
            if existing is None or generated_at > existing[1]:
                selected[key] = candidate
    sources = tuple(sorted({
        source for _value, _as_of, hashes in selected.values() for source in hashes
    }))
    return selected, sources


def run_calibration_preflight(
    *,
    training_pointer: Path,
    source_cache: Path,
    frozen_pregame_root: Path,
    official_postgame_root: Path,
    output_generation_root: Path,
    output: Path,
    builder_revision: str,
) -> dict[str, Any]:
    if not _COMMIT.fullmatch(builder_revision):
        raise ValueError("builder_revision must be a full Git SHA-1")
    pointer = resolve_training_pointer(training_pointer)
    if not frozen_pregame_root.is_dir():
        raise ValueError("frozen pregame root must be a directory")
    if not official_postgame_root.is_dir():
        raise ValueError("official postgame root must be a directory")
    indexed = _index_verified_source_cache(source_cache)
    expected = tuple(pointer.manifest["source_hashes"])
    missing = tuple(sorted(set(expected) - set(indexed)))
    report: dict[str, Any] = {
        "schema_version": CALIBRATION_PREFLIGHT_SCHEMA,
        "status": "deferred",
        "training_window": [value.isoformat() for value in INITIAL_TRAINING_WINDOW],
        "initial_validation_window": [value.isoformat() for value in INITIAL_VALIDATION_WINDOW],
        "source_generation_id": pointer.generation_id,
        "source_manifest_hash": pointer.manifest_hash,
        "source_logical_schema_hash": pointer.manifest["logical_schema_hash"],
        "missing_source_sha256": list(missing),
        "family_missing_source_sha256": {
            family: list(missing)
            for family in ("first_five", "handoff", "run_conversion")
        },
        "family_statuses": {
            "first_five": "deferred",
            "handoff": "deferred",
            "run_conversion": "deferred",
        },
        "coverage": None,
        "output_generation_id": None,
        "output_manifest_hash": None,
        "builder_revision": builder_revision,
    }
    if missing:
        _write_atomic_json(output, report)
        return report
    start = max(INITIAL_TRAINING_WINDOW[0], date.fromisoformat(pointer.manifest["min_game_date"]))
    end = min(INITIAL_VALIDATION_WINDOW[1], date.fromisoformat(pointer.manifest["max_game_date"]))
    if start > end:
        _write_atomic_json(output, report)
        return report
    try:
        games = load_normalized_source_cache(
            source_cache,
            start=start,
            end=end,
            regular_season_only=True,
        )
        dataset = build_training_rows(games, regular_season_only=True)
    except TrainingDataError:
        _write_atomic_json(output, report)
        return report
    rebuilt_hashes = _rebuilt_source_hashes(dataset)
    if not set(rebuilt_hashes).issubset(set(expected)):
        raise ValueError("rebuilt rows do not match the verified v3 source-hash ledger")
    try:
        handoff_labels = _load_handoff_labels(source_cache, games)
    except (TrainingDataError, SourceCacheError):
        handoff_labels = {}
    lineups, lineup_sources = _load_historical_lineups(source_cache, games)
    base_bridge, frozen_sources = _load_frozen_bridge_expectations(
        frozen_pregame_root, games,
    )
    verified = tuple(
        sorted(set(expected) | set(lineup_sources) | set(frozen_sources))
    )
    generation = build_calibration_generation(
        source_dataset=dataset,
        games=games,
        source_pointer=pointer,
        verified_source_sha256=verified,
        handoff_labels=handoff_labels,
        base_bridge_expectations=base_bridge,
        historical_lineups=lineups,
    )
    publication = publish_calibration_generation(
        generation,
        output_generation_root,
        builder_revision=builder_revision,
    )
    coverage = inspect_calibration_coverage(generation)
    report.update({
        "status": (
            "ready"
            if all(value == "ready" for value in coverage.family_statuses.values())
            else "deferred"
        ),
        "family_statuses": coverage.family_statuses,
        "family_missing_source_sha256": {
            "first_five": [], "handoff": [], "run_conversion": [],
        },
        "coverage": coverage.to_dict(),
        "output_generation_id": publication.generation_id,
        "output_manifest_hash": publication.manifest_hash,
    })
    _write_atomic_json(output, report)
    return report


__all__ = [
    "CALIBRATION_LOGICAL_SCHEMA_HASH",
    "CALIBRATION_LOGICAL_SCHEMA_VERSION",
    "INITIAL_TRAINING_WINDOW",
    "INITIAL_VALIDATION_WINDOW",
    "CalibrationCohort",
    "CalibrationCoverage",
    "CalibrationGeneration",
    "ConversionSupportTrainingRow",
    "FirstFiveTrainingRow",
    "HandoffTrainingRow",
    "VerifiedTrainingPointer",
    "build_calibration_cohort",
    "build_calibration_generation",
    "calibration_row_from_dict",
    "inspect_calibration_coverage",
    "publish_calibration_generation",
    "resolve_training_pointer",
    "run_calibration_preflight",
    "validate_calibration_generation",
]
