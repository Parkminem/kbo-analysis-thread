"""Strict calibration training rows, coverage, and immutable preflight output."""

from __future__ import annotations

import base64
from collections import Counter
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, fields
from datetime import date, datetime, timedelta
import errno
import fcntl
import hashlib
from itertools import count
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time
from types import MappingProxyType
from typing import Any, Iterable, Iterator, Mapping, Sequence
import unicodedata

import pyarrow as pa

from analysis_tools.model_v2.config import load_config_bytes
from analysis_tools.model_v2.live_input import LiveInputError, compile_live_game
from analysis_tools.model_v2.live_priors import LivePriorError, load_live_prior_snapshot
from analysis_tools.model_v2.live_sources import LiveSourceError, load_live_source_manifest
from analysis_tools.model_v2.schemas import PostgameArtifact
from analysis_tools.model_v2.snapshots import (
    ArtifactConflictError,
    ArtifactCorruptionError,
    ArtifactRevisionMismatchError,
    ArtifactSelectionCorruptionError,
    UnsafeArtifactPathError,
    read_latest_artifact,
)
from analysis_tools.model_v2.sources import (
    NORMALIZER_REVISION,
    SourceCacheError,
    SourceSnapshotCache,
    canonical_json_hash,
    read_verified_source_envelope,
)
from analysis_tools.model_v2.training_data import (
    BullpenSegmentRow,
    MAX_PARQUET_FILE_BYTES,
    RUN_CONVERSION_MAX_COUNT,
    RUN_CONVERSION_MINIMUM_TRAINING_ROWS,
    RUN_CONVERSION_MINIMUM_VISUAL_PLAYERS,
    TRAINING_GENERATION_FILES,
    NormalizedHandoffLabel,
    NormalizedHistoricalGame,
    StarterAppearanceRow,
    TeamGameSegmentRow,
    TrainingDataError,
    TrainingDataset,
    _deduplicate_terminal_states,
    _handoff_labels_from_cache,
    build_training_rows,
    load_normalized_source_cache,
    read_parquet_descriptor,
    read_training_dataset_from_descriptors,
    read_training_generation_snapshot,
    write_parquet_descriptor,
    write_training_dataset,
)
from analysis_tools.model_v2.training_store import (
    RootHandle,
    TrainingStoreError,
    hash_descriptor as _hash_open_descriptor,
    open_directory_at as _open_secure_directory_at,
    open_regular_at as _open_secure_regular_at,
    open_root_handle as _open_secure_root_handle,
    publication_lock as _secure_publication_lock,
    publication_read_lock as _secure_publication_read_lock,
    read_descriptor as _read_open_descriptor,
    verify_entry as _verify_open_entry,
)
from analysis_tools.pregame_pipeline.publisher import (
    verify_checksums,
    verify_publication_binding,
)


INITIAL_TRAINING_WINDOW = (date(2024, 3, 1), date(2025, 12, 31))
INITIAL_VALIDATION_WINDOW = (date(2026, 3, 1), date(2026, 6, 18))
LEGACY_CALIBRATION_LOGICAL_SCHEMA_VERSION = "4.0"
CALIBRATION_LOGICAL_SCHEMA_VERSION = "4.1"
CALIBRATION_GENERATION_SCHEMA = "calibration-training-generation.v1"
CALIBRATION_PREFLIGHT_SCHEMA = "calibration-preflight.v1"
CALIBRATION_MANIFEST = "calibration-training-manifest-v1.json"
CALIBRATION_CURRENT = "current"
_PREFLIGHT_TRANSACTION = ".calibration-preflight-transaction-v1.json"
_PREFLIGHT_TRANSACTION_SCHEMA = "calibration-preflight-transaction.v1"
_PREFLIGHT_MARKER_SCHEMA = "calibration-preflight-transaction-marker.v1"
_PREFLIGHT_JOURNAL_PREFIX = ".calibration-transaction-"
_PREFLIGHT_JOURNAL_SUFFIX = ".json"
_COORDINATOR_TRANSACTION = (
    ".calibration-preflight-coordinator-transaction-v1.json"
)
_COORDINATOR_TRANSACTION_SCHEMA = "calibration-preflight-coordinator.v1"
_COORDINATOR_LOCK = ".calibration-preflight-coordinator.lock"
MAX_JSON_BYTES = 32 * 1024 * 1024
MAX_CALIBRATION_REPORT_BYTES = 25 * 1024 * 1024
# Every valid pointer has this exact canonical shape and byte length.
MAX_CALIBRATION_POINTER_BYTES = len(
    b'{"generation_id":"g-'
    + (b"0" * 64)
    + b'","manifest_hash":"sha256:'
    + (b"0" * 64)
    + b'"}\n'
)
# Filesystem path text and the fixed transaction metadata must fit this allowance;
# the exact serialized journal is checked before it becomes visible.
_MAX_TRANSACTION_JSON_OVERHEAD = 64 * 1024
MAX_CALIBRATION_TRANSACTION_BYTES = (
    2 * 4 * ((MAX_CALIBRATION_REPORT_BYTES + 2) // 3)
    + 2 * 4 * ((MAX_CALIBRATION_POINTER_BYTES + 2) // 3)
    + _MAX_TRANSACTION_JSON_OVERHEAD
)
MAX_SOURCE_FILES = 250_000
MAX_LEGACY_REPORT_DIRECTORY_ENTRIES = 4_096
MAX_LEGACY_REPORT_JOURNALS = 64
_INTERNAL_NAME_COUNTER = count()

_SHA256 = re.compile(r"^sha256:[0-9a-f]{64}$")
_GENERATION_ID = re.compile(r"^g-[0-9a-f]{64}$")
_COMMIT = re.compile(r"^[0-9a-f]{40}$")
_LEGACY_REPORT_JOURNAL = re.compile(
    r"^\.calibration-transaction-[0-9a-f]{64}\.json$"
)
_GAME_ID = re.compile(r"^\d{8}-[A-Z0-9]+-[A-Z0-9]+(?:-G[12])?$")
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_REASON = re.compile(r"^[a-z][a-z0-9_]{0,127}$")

_LEGACY_CALIBRATION_FILES = MappingProxyType({
    "first-five-training": "first-five-training-v1.parquet",
    "handoff-training": "handoff-training-v1.parquet",
    "conversion-support-training": "conversion-support-training-v1.parquet",
})
_CALIBRATION_FILES = MappingProxyType({
    "first-five-training": "first-five-training-v1.parquet",
    "handoff-training": "handoff-training-v1.parquet",
    "conversion-support-training": "conversion-support-training-v2.parquet",
})
_BASE_MANIFEST_COPY = "base-training-manifest-v3.json"
_EXPECTED_CALIBRATION_FILES = frozenset({
    *TRAINING_GENERATION_FILES,
    *_CALIBRATION_FILES.values(),
    _BASE_MANIFEST_COPY,
})
_CALIBRATION_MANIFEST_FIELDS = frozenset({
    "schema_version", "logical_schema_version", "logical_schema_hash",
    "builder_revision", "generation_id", "source_generation_id",
    "source_manifest_hash", "source_logical_schema_hash",
    "rebuilt_training_generation_id", "rebuilt_training_manifest_hash",
    "canonical_training_hash", "date_boundaries", "row_counts",
    "table_schema_hashes", "file_hashes", "file_row_groups",
    "source_sha256", "first_five_evidence_bindings",
    "handoff_evidence_bindings", "exclusions",
    "family_statuses", "coverage_hash",
})


def _calibration_files_for_version(
    logical_schema_version: str,
) -> Mapping[str, str]:
    if logical_schema_version == LEGACY_CALIBRATION_LOGICAL_SCHEMA_VERSION:
        return _LEGACY_CALIBRATION_FILES
    if logical_schema_version == CALIBRATION_LOGICAL_SCHEMA_VERSION:
        return _CALIBRATION_FILES
    raise ValueError("calibration logical schema version is invalid")


def _expected_calibration_files(logical_schema_version: str) -> frozenset[str]:
    calibration_files = _calibration_files_for_version(logical_schema_version)
    return frozenset({
        *TRAINING_GENERATION_FILES,
        *calibration_files.values(),
        _BASE_MANIFEST_COPY,
    })


def _in_calibration_partition(game_date: date) -> bool:
    return (
        INITIAL_TRAINING_WINDOW[0] <= game_date <= INITIAL_TRAINING_WINDOW[1]
        or INITIAL_VALIDATION_WINDOW[0] <= game_date <= INITIAL_VALIDATION_WINDOW[1]
    )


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


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"nonfinite JSON constant: {value}")


def _validate_finite_json(value: Any) -> None:
    if type(value) is float and not math.isfinite(value):
        raise ValueError("JSON contains a nonfinite number")
    if type(value) is dict:
        for item in value.values():
            _validate_finite_json(item)
    elif type(value) is list:
        for item in value:
            _validate_finite_json(item)


def _read_json(path: Path, label: str) -> tuple[dict[str, Any], bytes]:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"{label} must be a regular file: {path}")
    data = path.read_bytes()
    if len(data) > MAX_JSON_BYTES:
        raise ValueError(f"{label} exceeds size limit")
    try:
        value = json.loads(
            data.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_json_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
        raise ValueError(f"{label} is invalid JSON: {error}") from error
    if type(value) is not dict:
        raise ValueError(f"{label} must contain an object")
    _validate_finite_json(value)
    return value, data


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


def _conversion_count(
    value: Any,
    label: str,
    *,
    optional: bool = False,
    maximum: int = RUN_CONVERSION_MAX_COUNT,
) -> int | None:
    parsed = _nonnegative_int(value, label, optional=optional)
    if parsed is not None and parsed > maximum:
        raise ValueError(f"{label} must be a bounded nonnegative integer")
    return parsed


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
            or not _SAFE_ID.fullmatch(self.park_id)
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
class ConversionSupportTrainingRowV1(_CalibrationRow):
    """Immutable reader contract for calibration logical schema 4.0."""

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
        for value, label in (
            (
                self.top_six_extra_base_hit_density,
                "top_six_extra_base_hit_density",
            ),
            (self.ground_ball_double_play_rate, "ground_ball_double_play_rate"),
            (self.runner_advancement_rate, "runner_advancement_rate"),
        ):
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
        if self.eligible and (
            len(self.lineup_player_ids) != 9
            or any(value is None for value in required)
        ):
            raise ValueError(
                "eligible conversion row requires complete source-backed evidence"
            )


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
    traffic_lift: float | None = None
    traffic_lift_opportunities: int | None = None
    damage_lift: float | None = None
    damage_lift_opportunities: int | None = None
    conversion_lift: float | None = None
    conversion_lift_opportunities: int | None = None
    top_six_extra_base_hit_prior: float | None = None
    top_six_adjacency_prior: float | None = None
    ground_ball_double_play_prior: float | None = None
    runner_advancement_prior: float | None = None

    def __post_init__(self) -> None:
        _validate_common(self, "conversion-support-training-row.v2")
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
            (self.traffic_lift, "traffic_lift"),
            (self.damage_lift, "damage_lift"),
            (self.conversion_lift, "conversion_lift"),
            (self.top_six_extra_base_hit_density, "top_six_extra_base_hit_density"),
            (self.ground_ball_double_play_rate, "ground_ball_double_play_rate"),
            (self.runner_advancement_rate, "runner_advancement_rate"),
            (self.top_six_extra_base_hit_prior, "top_six_extra_base_hit_prior"),
            (self.top_six_adjacency_prior, "top_six_adjacency_prior"),
            (self.ground_ball_double_play_prior, "ground_ball_double_play_prior"),
            (self.runner_advancement_prior, "runner_advancement_prior"),
        )
        for value, label in rates:
            parsed = _finite(value, label, optional=True)
            minimum = -1 if label.endswith("_lift") else 0
            if parsed is not None and not minimum <= parsed <= 1:
                raise ValueError(f"{label} is outside its valid range")
        count_fields = (
            "traffic_lift_opportunities",
            "damage_lift_opportunities",
            "conversion_lift_opportunities",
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
            _conversion_count(getattr(self, name), name, optional=True)
        _validate_conversion_adjacency_counts(
            self.top_six_connected_pairs,
            self.top_six_lineup_break_count,
            self.top_six_adjacency_opportunities,
            label="top-six adjacency",
        )
        for name in ("traffic_lift", "damage_lift", "conversion_lift"):
            value = getattr(self, name)
            opportunities = getattr(self, f"{name}_opportunities")
            if (value is None) != (opportunities is None):
                raise ValueError(f"{name} value and opportunities must be observed together")
            if value is not None and opportunities <= 0:
                raise ValueError(f"{name} requires positive opportunities")
        if self.lineup_size is not None and self.lineup_size != 9:
            raise ValueError("lineup_size must be nine when observed")
        if (
            self.visual_players is not None
            and self.lineup_size is not None
            and self.visual_players > self.lineup_size
        ):
            raise ValueError("visual_players cannot exceed lineup_size")
        if (
            self.eligible
            and self.visual_players is not None
            and self.visual_players < RUN_CONVERSION_MINIMUM_VISUAL_PLAYERS
        ):
            raise ValueError(
                "eligible conversion row requires minimum Visual coverage"
            )
        required = (
            self.traffic_lift,
            self.traffic_lift_opportunities,
            self.damage_lift,
            self.damage_lift_opportunities,
            self.conversion_lift,
            self.conversion_lift_opportunities,
            self.top_six_extra_base_hit_density,
            self.top_six_extra_base_hit_opportunities,
            self.top_six_connected_pairs,
            self.top_six_lineup_break_count,
            self.top_six_adjacency_opportunities,
            self.ground_ball_double_play_rate,
            self.ground_ball_double_play_opportunities,
            self.top_six_extra_base_hit_prior,
            self.top_six_adjacency_prior,
            self.ground_ball_double_play_prior,
            self.visual_players,
            self.lineup_size,
            self.effective_plate_appearances,
        )
        if self.eligible and (len(self.lineup_player_ids) != 9 or any(value is None for value in required)):
            raise ValueError("eligible conversion row requires complete source-backed evidence")
        runner_missing = (
            self.runner_advancement_rate is None
            and self.runner_advancement_prior is None
            and self.runner_advancement_opportunities in (None, 0)
        )
        runner_observed = (
            self.runner_advancement_rate is not None
            and self.runner_advancement_prior is not None
            and self.runner_advancement_opportunities is not None
            and self.runner_advancement_opportunities > 0
        )
        if not runner_missing and not runner_observed:
            raise ValueError(
                "runner advancement value, opportunities, and prior must be observed together"
            )


def _validate_conversion_adjacency_counts(
    connected_pairs: Any,
    lineup_break_count: Any,
    opportunities: Any,
    *,
    label: str,
) -> tuple[int | None, int | None, int | None]:
    values = (connected_pairs, lineup_break_count, opportunities)
    if all(value is None for value in values):
        return None, None, None
    if any(value is None for value in values):
        raise ValueError(f"{label} counts must be observed together")
    connected = _conversion_count(
        connected_pairs, f"{label} connected_pairs", maximum=5
    )
    breaks = _conversion_count(
        lineup_break_count, f"{label} lineup_break_count", maximum=5
    )
    total = _conversion_count(
        opportunities, f"{label} opportunities", maximum=5
    )
    if any(value > 5 for value in (connected, breaks, total)):
        raise ValueError(f"{label} counts must be bounded by five")
    if total != 5 or connected + breaks != total:
        raise ValueError(f"{label} counts are inconsistent")
    return connected, breaks, total


@dataclass(frozen=True)
class HistoricalConversionEvidence:
    """Pregame-only aggregate evidence for one historical batting order."""

    schema_version: str
    game_id: str
    game_date: date
    scheduled_first_pitch: datetime
    batting_team_id: str
    lineup_player_ids: tuple[str, ...]
    source_sha256: tuple[str, ...]
    feature_as_of: datetime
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
    traffic_lift: float | None = None
    traffic_lift_opportunities: int | None = None
    damage_lift: float | None = None
    damage_lift_opportunities: int | None = None
    conversion_lift: float | None = None
    conversion_lift_opportunities: int | None = None
    top_six_extra_base_hit_prior: float | None = None
    top_six_adjacency_prior: float | None = None
    ground_ball_double_play_prior: float | None = None
    runner_advancement_prior: float | None = None

    def __post_init__(self) -> None:
        if self.schema_version != "historical-conversion-evidence.v1":
            raise ValueError("historical conversion evidence schema_version is invalid")
        if type(self.game_id) is not str or not _GAME_ID.fullmatch(self.game_id):
            raise ValueError("historical conversion evidence game_id is invalid")
        if type(self.game_date) is not date or type(self.game_date) is datetime:
            raise ValueError("historical conversion evidence game_date is invalid")
        first_pitch = _kst(
            self.scheduled_first_pitch, "historical scheduled_first_pitch",
        )
        feature_as_of = _kst(
            self.feature_as_of, "historical conversion feature_as_of",
        )
        if first_pitch.date() != self.game_date or feature_as_of >= first_pitch:
            raise ValueError("historical conversion evidence timing is invalid")
        _team(self.batting_team_id, "historical batting_team_id")
        if (
            type(self.lineup_player_ids) is not tuple
            or len(self.lineup_player_ids) != 9
            or len(set(self.lineup_player_ids)) != 9
            or any(
                type(value) is not str or not _SAFE_ID.fullmatch(value)
                for value in self.lineup_player_ids
            )
        ):
            raise ValueError("historical conversion lineup must contain nine stable IDs")
        if (
            type(self.source_sha256) is not tuple
            or not self.source_sha256
            or self.source_sha256 != tuple(sorted(set(self.source_sha256)))
            or any(
                type(value) is not str or not _SHA256.fullmatch(value)
                for value in self.source_sha256
            )
        ):
            raise ValueError("historical conversion source_sha256 is invalid")
        for value, label in (
            (self.traffic_lift, "traffic_lift"),
            (self.damage_lift, "damage_lift"),
            (self.conversion_lift, "conversion_lift"),
            (self.top_six_extra_base_hit_density, "top_six_extra_base_hit_density"),
            (self.ground_ball_double_play_rate, "ground_ball_double_play_rate"),
            (self.runner_advancement_rate, "runner_advancement_rate"),
            (self.top_six_extra_base_hit_prior, "top_six_extra_base_hit_prior"),
            (self.top_six_adjacency_prior, "top_six_adjacency_prior"),
            (self.ground_ball_double_play_prior, "ground_ball_double_play_prior"),
            (self.runner_advancement_prior, "runner_advancement_prior"),
        ):
            parsed = _finite(value, label, optional=True)
            minimum = -1 if label.endswith("_lift") else 0
            if parsed is not None and not minimum <= parsed <= 1:
                raise ValueError(f"{label} is outside its valid range")
        for name in (
            "traffic_lift_opportunities",
            "damage_lift_opportunities",
            "conversion_lift_opportunities",
            "top_six_extra_base_hit_opportunities",
            "top_six_connected_pairs",
            "top_six_lineup_break_count",
            "top_six_adjacency_opportunities",
            "ground_ball_double_play_opportunities",
            "runner_advancement_opportunities",
            "visual_players",
            "lineup_size",
            "effective_plate_appearances",
        ):
            _nonnegative_int(getattr(self, name), name, optional=True)
        for name in ("traffic_lift", "damage_lift", "conversion_lift"):
            value = getattr(self, name)
            opportunities = getattr(self, f"{name}_opportunities")
            if (value is None) != (opportunities is None):
                raise ValueError(f"{name} value and opportunities must be observed together")
            if value is not None and opportunities <= 0:
                raise ValueError(f"{name} requires positive opportunities")
        _validate_conversion_adjacency_counts(
            self.top_six_connected_pairs,
            self.top_six_lineup_break_count,
            self.top_six_adjacency_opportunities,
            label="historical top-six adjacency",
        )
        if self.lineup_size is not None and self.lineup_size != 9:
            raise ValueError("historical lineup_size must be nine when observed")
        if (
            self.visual_players is not None
            and self.lineup_size is not None
            and self.visual_players > self.lineup_size
        ):
            raise ValueError("historical visual_players exceeds lineup_size")


CalibrationTrainingRow = (
    FirstFiveTrainingRow
    | HandoffTrainingRow
    | ConversionSupportTrainingRowV1
    | ConversionSupportTrainingRow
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
        "conversion-support-training-row.v1": ConversionSupportTrainingRowV1,
        "conversion-support-training-row.v2": ConversionSupportTrainingRow,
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
    if row_type in (
        ConversionSupportTrainingRowV1,
        ConversionSupportTrainingRow,
    ):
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
    source_dataset: TrainingDataset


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
    try:
        snapshot = read_training_generation_snapshot(path)
    except TrainingDataError as error:
        raise ValueError(
            f"training source generation failed deep validation: {error}"
        ) from error
    generation_id = snapshot.generation_id
    manifest_hash = snapshot.manifest_hash
    manifest = snapshot.manifest
    if set(manifest) != _V3_MANIFEST_FIELDS:
        raise ValueError("training manifest fields are invalid")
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
    return VerifiedTrainingPointer(
        path,
        generation_id,
        manifest_hash,
        snapshot.manifest_path.parent,
        MappingProxyType(dict(manifest)),
        snapshot.dataset,
    )


def _starter_entry_band(outs: int) -> str:
    _nonnegative_int(outs, "starter outs")
    if outs < 15:
        return "early"
    return str(min(9, outs // 3 + 1))


@dataclass(frozen=True)
class _VerifiedParkEvidenceAnchor:
    game_id: str
    park_id: str
    source_sha256: tuple[str, ...]

    def __post_init__(self) -> None:
        if type(self.game_id) is not str or not _GAME_ID.fullmatch(self.game_id):
            raise ValueError("park evidence game_id is invalid")
        if type(self.park_id) is not str or not _SAFE_ID.fullmatch(self.park_id):
            raise ValueError("park evidence park_id is invalid")
        if (
            type(self.source_sha256) is not tuple
            or not self.source_sha256
            or self.source_sha256 != tuple(sorted(set(self.source_sha256)))
            or any(
                type(value) is not str or not _SHA256.fullmatch(value)
                for value in self.source_sha256
            )
        ):
            raise ValueError("park evidence source hashes are invalid")


@dataclass(frozen=True)
class _FirstFiveEvidenceBinding:
    game_id: str
    batting_team_id: str
    park_id: str | None
    starter_entry_band: str | None
    park_source_sha256: tuple[str, ...]
    starter_source_sha256: tuple[str, ...]

    def __post_init__(self) -> None:
        if type(self.game_id) is not str or not _GAME_ID.fullmatch(self.game_id):
            raise ValueError("first-five evidence game_id is invalid")
        _team(self.batting_team_id, "first-five evidence batting_team_id")
        if self.park_id is not None and (
            type(self.park_id) is not str or not _SAFE_ID.fullmatch(self.park_id)
        ):
            raise ValueError("first-five evidence park_id is invalid")
        if self.starter_entry_band is not None and (
            type(self.starter_entry_band) is not str
            or self.starter_entry_band not in {"early", *map(str, range(1, 10))}
        ):
            raise ValueError("first-five evidence starter_entry_band is invalid")
        for values, label, observed in (
            (self.park_source_sha256, "park", self.park_id is not None),
            (
                self.starter_source_sha256,
                "starter",
                self.starter_entry_band is not None,
            ),
        ):
            if (
                type(values) is not tuple
                or values != tuple(sorted(set(values)))
                or any(
                    type(value) is not str or not _SHA256.fullmatch(value)
                    for value in values
                )
                or bool(values) != observed
            ):
                raise ValueError(
                    f"first-five {label} evidence missingness is invalid"
                )

    @property
    def source_sha256(self) -> tuple[str, ...]:
        return tuple(sorted(
            set(self.park_source_sha256) | set(self.starter_source_sha256)
        ))


@dataclass(frozen=True)
class _HandoffEvidenceBinding:
    game_id: str
    pitching_team_id: str
    starter_outs: int
    bridge_outs: int
    official_bridge_runs: int
    source_sha256: tuple[str, ...]

    def __post_init__(self) -> None:
        if type(self.game_id) is not str or not _GAME_ID.fullmatch(self.game_id):
            raise ValueError("handoff evidence binding game_id is invalid")
        _team(self.pitching_team_id, "handoff evidence pitching_team_id")
        _nonnegative_int(self.starter_outs, "handoff evidence starter_outs")
        _nonnegative_int(self.bridge_outs, "handoff evidence bridge_outs")
        _nonnegative_int(
            self.official_bridge_runs, "handoff evidence official_bridge_runs",
        )
        if (
            type(self.source_sha256) is not tuple
            or not self.source_sha256
            or self.source_sha256 != tuple(sorted(set(self.source_sha256)))
            or any(
                type(value) is not str or not _SHA256.fullmatch(value)
                for value in self.source_sha256
            )
        ):
            raise ValueError("handoff evidence binding source hashes are invalid")


@dataclass(frozen=True)
class _VerifiedHandoffEvidenceAnchor:
    game_id: str
    pitching_team_id: str
    starter_outs: int
    bridge_outs: int
    official_bridge_runs: int
    relay_source_sha256: tuple[str, ...]
    official_source_sha256: tuple[str, ...]
    bridge_source_sha256: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _HandoffEvidenceBinding(
            self.game_id,
            self.pitching_team_id,
            self.starter_outs,
            self.bridge_outs,
            self.official_bridge_runs,
            self.all_source_sha256,
        )
        for values, label in (
            (self.relay_source_sha256, "relay"),
            (self.official_source_sha256, "official"),
        ):
            if (
                type(values) is not tuple
                or not values
                or values != tuple(sorted(set(values)))
                or any(
                    type(value) is not str or not _SHA256.fullmatch(value)
                    for value in values
                )
            ):
                raise ValueError(
                    f"verified handoff {label} source hashes are invalid"
                )
        if (
            type(self.bridge_source_sha256) is not tuple
            or self.bridge_source_sha256
            != tuple(sorted(set(self.bridge_source_sha256)))
            or any(
                type(value) is not str or not _SHA256.fullmatch(value)
                for value in self.bridge_source_sha256
            )
        ):
            raise ValueError(
                "verified handoff bridge source hashes are invalid"
            )

    @property
    def source_sha256(self) -> tuple[str, ...]:
        return tuple(sorted(
            set(self.relay_source_sha256) | set(self.official_source_sha256)
        ))

    @property
    def all_source_sha256(self) -> tuple[str, ...]:
        return tuple(sorted(
            set(self.source_sha256) | set(self.bridge_source_sha256)
        ))

    def with_bridge_sources(
        self, values: tuple[str, ...],
    ) -> _VerifiedHandoffEvidenceAnchor:
        return _VerifiedHandoffEvidenceAnchor(
            self.game_id,
            self.pitching_team_id,
            self.starter_outs,
            self.bridge_outs,
            self.official_bridge_runs,
            self.relay_source_sha256,
            self.official_source_sha256,
            tuple(sorted(set(values))),
        )

    @property
    def claim(self) -> _HandoffEvidenceBinding:
        return _HandoffEvidenceBinding(
            self.game_id,
            self.pitching_team_id,
            self.starter_outs,
            self.bridge_outs,
            self.official_bridge_runs,
            self.all_source_sha256,
        )


@dataclass(frozen=True)
class CalibrationGeneration:
    source_generation_id: str
    source_manifest_hash: str
    source_logical_schema_hash: str
    base_dataset: TrainingDataset | None
    first_five_rows: tuple[FirstFiveTrainingRow, ...]
    handoff_rows: tuple[HandoffTrainingRow, ...]
    conversion_rows: tuple[
        ConversionSupportTrainingRowV1 | ConversionSupportTrainingRow, ...
    ]
    verified_source_sha256: tuple[str, ...] = ()
    source_training_root: Path | None = None
    handoff_evidence_bindings: tuple[_HandoffEvidenceBinding, ...] = ()
    verified_handoff_evidence_anchors: tuple[
        _VerifiedHandoffEvidenceAnchor, ...
    ] = ()
    first_five_evidence_bindings: tuple[_FirstFiveEvidenceBinding, ...] = ()
    verified_first_five_park_anchors: tuple[
        _VerifiedParkEvidenceAnchor, ...
    ] = ()
    logical_schema_version: str = CALIBRATION_LOGICAL_SCHEMA_VERSION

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
        if self.source_training_root is not None and not isinstance(self.source_training_root, Path):
            raise ValueError("source_training_root must be a Path when present")
        if (
            type(self.handoff_evidence_bindings) is not tuple
            or any(
                type(value) is not _HandoffEvidenceBinding
                for value in self.handoff_evidence_bindings
            )
            or self.handoff_evidence_bindings != tuple(sorted(
                self.handoff_evidence_bindings,
                key=lambda value: (value.game_id, value.pitching_team_id),
            ))
            or len({
                (value.game_id, value.pitching_team_id)
                for value in self.handoff_evidence_bindings
            }) != len(self.handoff_evidence_bindings)
        ):
            raise ValueError("handoff_evidence_bindings are invalid")
        if (
            type(self.verified_handoff_evidence_anchors) is not tuple
            or any(
                type(value) is not _VerifiedHandoffEvidenceAnchor
                for value in self.verified_handoff_evidence_anchors
            )
            or self.verified_handoff_evidence_anchors != tuple(sorted(
                self.verified_handoff_evidence_anchors,
                key=lambda value: (value.game_id, value.pitching_team_id),
            ))
            or len({
                (value.game_id, value.pitching_team_id)
                for value in self.verified_handoff_evidence_anchors
            }) != len(self.verified_handoff_evidence_anchors)
        ):
            raise ValueError("verified handoff evidence anchors are invalid")
        if (
            type(self.first_five_evidence_bindings) is not tuple
            or any(
                type(value) is not _FirstFiveEvidenceBinding
                for value in self.first_five_evidence_bindings
            )
            or self.first_five_evidence_bindings != tuple(sorted(
                self.first_five_evidence_bindings,
                key=lambda value: (value.game_id, value.batting_team_id),
            ))
            or len({
                (value.game_id, value.batting_team_id)
                for value in self.first_five_evidence_bindings
            }) != len(self.first_five_evidence_bindings)
        ):
            raise ValueError("first_five_evidence_bindings are invalid")
        if (
            type(self.verified_first_five_park_anchors) is not tuple
            or any(
                type(value) is not _VerifiedParkEvidenceAnchor
                for value in self.verified_first_five_park_anchors
            )
            or self.verified_first_five_park_anchors != tuple(sorted(
                self.verified_first_five_park_anchors,
                key=lambda value: value.game_id,
            ))
            or len({
                value.game_id for value in self.verified_first_five_park_anchors
            }) != len(self.verified_first_five_park_anchors)
        ):
            raise ValueError("verified first-five park evidence anchors are invalid")
        if self.logical_schema_version not in (
            LEGACY_CALIBRATION_LOGICAL_SCHEMA_VERSION,
            CALIBRATION_LOGICAL_SCHEMA_VERSION,
        ):
            raise ValueError("calibration logical_schema_version is invalid")
        for rows, row_type, label in (
            (self.first_five_rows, FirstFiveTrainingRow, "first_five_rows"),
            (self.handoff_rows, HandoffTrainingRow, "handoff_rows"),
        ):
            if (
                type(rows) is not tuple
                or any(type(row) is not row_type for row in rows)
                or rows != tuple(sorted(rows, key=_row_sort_key))
            ):
                raise ValueError(f"{label} must be a sorted tuple of strict rows")
        conversion_type = (
            ConversionSupportTrainingRowV1
            if self.logical_schema_version
            == LEGACY_CALIBRATION_LOGICAL_SCHEMA_VERSION
            else ConversionSupportTrainingRow
        )
        if (
            type(self.conversion_rows) is not tuple
            or any(type(row) is not conversion_type for row in self.conversion_rows)
            or self.conversion_rows
            != tuple(sorted(self.conversion_rows, key=_row_sort_key))
        ):
            raise ValueError("conversion_rows must match the logical schema version")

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
    logical_schema_version: str = CALIBRATION_LOGICAL_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if self.schema_version != "calibration-cohort.v1":
            raise ValueError("CalibrationCohort schema_version is invalid")
        if (
            (self.training_start, self.training_end) != INITIAL_TRAINING_WINDOW
            or (self.initial_validation_start, self.initial_validation_end)
            != INITIAL_VALIDATION_WINDOW
        ):
            raise ValueError("CalibrationCohort requires the hard date boundaries")
        if self.logical_schema_version not in (
            LEGACY_CALIBRATION_LOGICAL_SCHEMA_VERSION,
            CALIBRATION_LOGICAL_SCHEMA_VERSION,
        ):
            raise ValueError("CalibrationCohort logical schema is invalid")
        conversion_type = (
            ConversionSupportTrainingRowV1
            if self.logical_schema_version
            == LEGACY_CALIBRATION_LOGICAL_SCHEMA_VERSION
            else ConversionSupportTrainingRow
        )
        row_types = (
            FirstFiveTrainingRow,
            HandoffTrainingRow,
            conversion_type,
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
        generation.logical_schema_version,
    )


@dataclass(frozen=True)
class CalibrationCoverage:
    schema_version: str
    first_five_rows: int
    handoff_rows: int
    conversion_rows: int
    eligible_items: tuple[tuple[str, int], ...]
    training_eligible_items: tuple[tuple[str, int], ...]
    initial_validation_eligible_items: tuple[tuple[str, int], ...]
    exclusion_items: tuple[tuple[str, int], ...]
    training_exclusion_items: tuple[tuple[str, int], ...]
    initial_validation_exclusion_items: tuple[tuple[str, int], ...]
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
            (self.training_eligible_items, "training_eligible_items", None),
            (
                self.initial_validation_eligible_items,
                "initial_validation_eligible_items",
                None,
            ),
            (self.exclusion_items, "exclusion_items", _REASON),
            (self.training_exclusion_items, "training_exclusion_items", _REASON),
            (
                self.initial_validation_exclusion_items,
                "initial_validation_exclusion_items",
                _REASON,
            ),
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
        training_eligible = dict(self.training_eligible_items)
        validation_eligible = dict(self.initial_validation_eligible_items)
        if (
            set(training_eligible) - set(expected_counts)
            or set(validation_eligible) - set(expected_counts)
            or any(
                training_eligible.get(key, 0) + validation_eligible.get(key, 0)
                != value
                for key, value in expected_counts.items()
            )
        ):
            raise ValueError(
                "CalibrationCoverage partition eligible counts are inconsistent"
            )
        if (
            type(self.family_status_items) is not tuple
            or self.family_status_items
            != tuple(sorted(self.family_status_items))
            or len({key for key, _value in self.family_status_items})
            != len(self.family_status_items)
        ):
            raise ValueError("CalibrationCoverage family_status_items are invalid")
        logical_version = _logical_version_for_hash(self.logical_schema_hash)
        statuses = dict(self.family_status_items)
        if set(statuses) != set(expected_counts) or any(
            status != _family_status(
                family,
                training_eligible.get(family, 0),
                logical_version=logical_version,
            )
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
        _logical_version_for_hash(self.logical_schema_hash)

    @property
    def eligible(self) -> dict[str, int]:
        return dict(self.eligible_items)

    @property
    def training_eligible(self) -> dict[str, int]:
        values = {family: 0 for family in ("first_five", "handoff", "run_conversion")}
        values.update(self.training_eligible_items)
        return values

    @property
    def initial_validation_eligible(self) -> dict[str, int]:
        values = {family: 0 for family in ("first_five", "handoff", "run_conversion")}
        values.update(self.initial_validation_eligible_items)
        return values

    @property
    def exclusions(self) -> dict[str, int]:
        return dict(self.exclusion_items)

    @property
    def training_exclusions(self) -> dict[str, int]:
        return dict(self.training_exclusion_items)

    @property
    def initial_validation_exclusions(self) -> dict[str, int]:
        return dict(self.initial_validation_exclusion_items)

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
            "training_eligible": self.training_eligible,
            "initial_validation_eligible": self.initial_validation_eligible,
            "exclusions": self.exclusions,
            "training_exclusions": self.training_exclusions,
            "initial_validation_exclusions": self.initial_validation_exclusions,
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


def _logical_contract(conversion_type: type[CalibrationTrainingRow]) -> dict[str, Any]:
    return {
        "FirstFiveTrainingRow": [
            (field.name, str(field.type)) for field in fields(FirstFiveTrainingRow)
        ],
        "HandoffTrainingRow": [
            (field.name, str(field.type)) for field in fields(HandoffTrainingRow)
        ],
        "ConversionSupportTrainingRow": [
            (field.name, str(field.type)) for field in fields(conversion_type)
        ],
    }


_LEGACY_LOGICAL_CONTRACT = _logical_contract(ConversionSupportTrainingRowV1)
LEGACY_CALIBRATION_LOGICAL_SCHEMA_HASH = canonical_json_hash({
    "logical_schema_version": LEGACY_CALIBRATION_LOGICAL_SCHEMA_VERSION,
    "rows": _LEGACY_LOGICAL_CONTRACT,
})
_LOGICAL_CONTRACT = _logical_contract(ConversionSupportTrainingRow)
CALIBRATION_LOGICAL_SCHEMA_HASH = canonical_json_hash({
    "logical_schema_version": CALIBRATION_LOGICAL_SCHEMA_VERSION,
    "rows": _LOGICAL_CONTRACT,
})


def _logical_version_for_hash(logical_schema_hash: str) -> str:
    versions = {
        LEGACY_CALIBRATION_LOGICAL_SCHEMA_HASH: (
            LEGACY_CALIBRATION_LOGICAL_SCHEMA_VERSION
        ),
        CALIBRATION_LOGICAL_SCHEMA_HASH: CALIBRATION_LOGICAL_SCHEMA_VERSION,
    }
    try:
        return versions[logical_schema_hash]
    except (KeyError, TypeError) as error:
        raise ValueError("CalibrationCoverage logical_schema_hash is invalid") from error


def _family_status(
    family: str,
    training_rows: int,
    *,
    logical_version: str,
) -> str:
    minimum = 1
    if (
        family == "run_conversion"
        and logical_version == CALIBRATION_LOGICAL_SCHEMA_VERSION
    ):
        minimum = RUN_CONVERSION_MINIMUM_TRAINING_ROWS
    return "ready" if training_rows >= minimum else "deferred"


def inspect_calibration_coverage(
    value: CalibrationGeneration | CalibrationCohort,
) -> CalibrationCoverage:
    cohort = value if type(value) is CalibrationCohort else build_calibration_cohort(value)
    logical_version = cohort.logical_schema_version
    eligible_rows = (*cohort.training_rows, *cohort.initial_validation_rows)
    eligible = Counter(_component(row) for row in eligible_rows)
    training_eligible = Counter(_component(row) for row in cohort.training_rows)
    validation_eligible = Counter(
        _component(row) for row in cohort.initial_validation_rows
    )
    exclusions: Counter[str] = Counter(cohort.partition_exclusions)
    training_exclusions: Counter[str] = Counter()
    validation_exclusions: Counter[str] = Counter()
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
            training_exclusions.update(row.exclusion_reasons)
        elif INITIAL_VALIDATION_WINDOW[0] <= row.game_date <= INITIAL_VALIDATION_WINDOW[1]:
            block = "initial_validation"
            validation_exclusions.update(row.exclusion_reasons)
        else:
            block = "outside"
        excluded_by_date_block[f"{block}:{component}"] += 1
    sources = tuple(sorted({value for row in (*eligible_rows, *cohort.excluded_rows) for value in row.source_sha256}))
    statuses = {
        component: _family_status(
            component,
            training_eligible.get(component, 0),
            logical_version=logical_version,
        )
        for component in ("first_five", "handoff", "run_conversion")
    }
    logical_schema_hash = (
        LEGACY_CALIBRATION_LOGICAL_SCHEMA_HASH
        if logical_version == LEGACY_CALIBRATION_LOGICAL_SCHEMA_VERSION
        else CALIBRATION_LOGICAL_SCHEMA_HASH
    )
    return CalibrationCoverage(
        "calibration-coverage.v1",
        eligible.get("first_five", 0),
        eligible.get("handoff", 0),
        eligible.get("run_conversion", 0),
        tuple(sorted(eligible.items())),
        tuple(sorted(training_eligible.items())),
        tuple(sorted(validation_eligible.items())),
        tuple(sorted(exclusions.items())),
        tuple(sorted(training_exclusions.items())),
        tuple(sorted(validation_exclusions.items())),
        tuple(sorted(by_date_block.items())),
        tuple(sorted(by_team.items())),
        tuple(sorted(excluded_by_component.items())),
        tuple(sorted(excluded_by_date_block.items())),
        tuple(sorted(excluded_by_team.items())),
        tuple(sorted(statuses.items())),
        sources,
        logical_schema_hash,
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
    historical_conversion_evidence: Mapping[
        tuple[str, str], HistoricalConversionEvidence
    ] | None = None,
    first_five_park_anchors: Mapping[
        str, _VerifiedParkEvidenceAnchor
    ] | None = None,
    handoff_evidence_anchors: Mapping[
        tuple[str, str], _VerifiedHandoffEvidenceAnchor
    ] | None = None,
    handoff_exclusion_reasons: Mapping[
        tuple[str, str], tuple[str, ...]
    ] | None = None,
    conversion_exclusion_reasons: Mapping[
        tuple[str, str], tuple[str, ...]
    ] | None = None,
) -> CalibrationGeneration:
    source_dataset = source_dataset.with_rows(
        row for row in source_dataset.all_rows if _in_calibration_partition(row.game_date)
    )
    expected_source_dataset = source_pointer.source_dataset.with_rows(
        row
        for row in source_pointer.source_dataset.all_rows
        if _in_calibration_partition(row.game_date)
    )
    if (
        source_dataset.training_hash != expected_source_dataset.training_hash
        or source_dataset.all_rows != expected_source_dataset.all_rows
        or source_dataset.source_hash_ledger != expected_source_dataset.source_hash_ledger
        or source_dataset.evidence_ledger != expected_source_dataset.evidence_ledger
        or source_dataset.response_evidence_ledger
        != expected_source_dataset.response_evidence_ledger
    ):
        raise ValueError("rebuilt training rows do not match verified source generation")
    verified = tuple(sorted(set(verified_source_sha256)))
    base_sources = {
        value
        for item in source_dataset.source_hash_ledger
        for value in item.source_hashes
    } | {value for row in source_dataset.all_rows for value in row.source_hashes}
    if not base_sources.issubset(set(verified)):
        raise ValueError("rebuilt training rows contain an unverified source hash")
    base_sources_by_game: dict[str, set[str]] = {}
    for row in source_dataset.all_rows:
        base_sources_by_game.setdefault(row.game_id, set()).update(
            row.source_hashes
        )
    games_by_id = {
        game.game_id: game
        for game in games
        if _in_calibration_partition(game.game_date)
    }
    team_rows = {
        (row.game_id, row.team_id, row.segment_id): row
        for row in source_dataset.team_game_segments
    }
    bullpen_rows = {
        (row.game_id, row.team_id): row for row in source_dataset.bullpen_segments
    }
    starter_rows = {
        (row.game_id, row.team_id): row
        for row in source_dataset.starter_appearances
    }
    if first_five_park_anchors is None:
        first_five_park_anchors = {}
    elif not isinstance(first_five_park_anchors, Mapping):
        raise ValueError("verified first-five park evidence anchors are invalid")
    else:
        first_five_park_anchors = dict(first_five_park_anchors)
    for game_id, anchor in first_five_park_anchors.items():
        if (
            type(game_id) is not str
            or type(anchor) is not _VerifiedParkEvidenceAnchor
            or game_id != anchor.game_id
            or game_id not in games_by_id
            or not set(anchor.source_sha256).issubset(set(verified))
        ):
            raise ValueError(
                "verified first-five park evidence anchor is not bound to source generation"
            )
    first_five_rows: list[FirstFiveTrainingRow] = []
    first_five_evidence_bindings: list[_FirstFiveEvidenceBinding] = []
    for game_id, game in sorted(games_by_id.items()):
        for team_id in (game.away_team_id, game.home_team_id):
            first = team_rows.get((game_id, team_id, "first_five"))
            full = team_rows.get((game_id, team_id, "full_game"))
            if first is None or full is None:
                continue
            opposing_team_id = (
                game.home_team_id
                if team_id == game.away_team_id
                else game.away_team_id
            )
            opposing_starter = starter_rows.get((game_id, opposing_team_id))
            park_anchor = first_five_park_anchors.get(game_id)
            binding = _FirstFiveEvidenceBinding(
                game_id,
                team_id,
                None if park_anchor is None else park_anchor.park_id,
                (
                    None
                    if opposing_starter is None
                    else _starter_entry_band(opposing_starter.labels.outs)
                ),
                () if park_anchor is None else park_anchor.source_sha256,
                () if opposing_starter is None else opposing_starter.source_hashes,
            )
            first_five_evidence_bindings.append(binding)
            first_five_rows.append(FirstFiveTrainingRow(
                "first-five-training-row.v1",
                game_id,
                game.game_date,
                game.scheduled_first_pitch,
                tuple(sorted(
                    set(first.source_hashes)
                    | set(full.source_hashes)
                    | set(binding.source_sha256)
                )),
                min(first.feature_as_of, full.feature_as_of),
                game.label_available_at,
                (),
                team_id,
                first.labels.runs,
                full.labels.runs,
                binding.park_id,
                binding.starter_entry_band,
            ))

    handoff_rows: list[HandoffTrainingRow] = []
    handoff_evidence_bindings: list[_HandoffEvidenceBinding] = []
    verified_handoff_evidence_anchors: list[
        _VerifiedHandoffEvidenceAnchor
    ] = []
    handoff_labels = handoff_labels or {}
    if handoff_evidence_anchors is None:
        handoff_evidence_anchors = {}
    elif not isinstance(handoff_evidence_anchors, Mapping):
        raise ValueError("verified handoff evidence anchors are invalid")
    else:
        handoff_evidence_anchors = dict(handoff_evidence_anchors)
    base_bridge_expectations = base_bridge_expectations or {}
    handoff_exclusion_reasons = handoff_exclusion_reasons or {}
    labels_by_side = {
        (game_id, label.team_id): label
        for game_id, labels in handoff_labels.items()
        for label in labels
    }
    for key, anchor in handoff_evidence_anchors.items():
        if (
            type(key) is not tuple
            or len(key) != 2
            or type(anchor) is not _VerifiedHandoffEvidenceAnchor
            or key != (anchor.game_id, anchor.pitching_team_id)
            or not set(anchor.relay_source_sha256).issubset(
                base_sources_by_game.get(anchor.game_id, set())
            )
            or not set(anchor.source_sha256).issubset(set(verified))
        ):
            raise ValueError(
                "verified handoff evidence anchor is not bound to source generation"
            )
        label = labels_by_side.get(key)
        if label is None or (
            (
                label.starter_outs,
                label.bridge_outs,
                label.official_bridge_runs,
                label.source_sha256,
            )
            != (
                anchor.starter_outs,
                anchor.bridge_outs,
                anchor.official_bridge_runs,
                anchor.source_sha256,
            )
        ):
            raise ValueError(
                "verified handoff evidence anchor disagrees with handoff label"
            )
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
            starter_row = starter_rows.get((game_id, starter.team_id))
            if starter_row is None:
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
                    tuple(sorted(
                        set(game.source_hashes)
                        | set(starter_row.source_hashes)
                        | set(bullpen.source_hashes)
                    )),
                    bullpen.feature_as_of,
                    game.label_available_at,
                    handoff_exclusion_reasons.get(
                        (game_id, starter.team_id),
                        ("missing_handoff_relay_interval",),
                    ),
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
            anchor = handoff_evidence_anchors.get((game_id, label.team_id))
            reasons = set()
            if base is None:
                reasons.update(handoff_exclusion_reasons.get(
                    (game_id, label.team_id),
                    ("missing_base_bridge_expectation",),
                ))
            if anchor is None:
                reasons.add("missing_bound_handoff_source_evidence")
            exposure = max(
                0.0, min(1.5, (15 - label.starter_outs) / 6.0)
            )
            base_value = None if base is None else base[0] * exposure
            feature_as_of = (
                bullpen.feature_as_of
                if base is None
                else max(bullpen.feature_as_of, base[1])
            )
            source_hashes = (
                set(label.source_sha256)
                | set(starter_row.source_hashes)
                | set(bullpen.source_hashes)
            )
            if base is not None:
                source_hashes.update(base[2])
            if anchor is not None:
                anchor = anchor.with_bridge_sources(
                    () if base is None else base[2]
                )
                handoff_evidence_bindings.append(anchor.claim)
                verified_handoff_evidence_anchors.append(anchor)
            handoff_rows.append(HandoffTrainingRow(
                "handoff-training-row.v1",
                game_id,
                game.game_date,
                game.scheduled_first_pitch,
                tuple(sorted(source_hashes)),
                feature_as_of,
                game.label_available_at,
                tuple(sorted(reasons)),
                label.team_id,
                label.starter_outs,
                label.bridge_outs,
                label.official_bridge_runs,
                base_value,
            ))

    conversion_rows: list[ConversionSupportTrainingRow] = []
    historical_lineups = historical_lineups or {}
    historical_conversion_evidence = historical_conversion_evidence or {}
    conversion_exclusion_reasons = conversion_exclusion_reasons or {}
    for key, evidence in historical_conversion_evidence.items():
        if (
            type(key) is not tuple
            or len(key) != 2
            or type(evidence) is not HistoricalConversionEvidence
            or key != (evidence.game_id, evidence.batting_team_id)
            or evidence.game_id not in games_by_id
        ):
            raise ValueError("historical conversion evidence identity is invalid")
        game = games_by_id[evidence.game_id]
        if (
            evidence.game_date != game.game_date
            or evidence.scheduled_first_pitch != game.scheduled_first_pitch
            or evidence.batting_team_id
            not in (game.away_team_id, game.home_team_id)
        ):
            raise ValueError("historical conversion evidence game binding is invalid")
        if not set(evidence.source_sha256).issubset(set(verified)):
            raise ValueError("historical conversion evidence source is unverified")
    for game_id, game in sorted(games_by_id.items()):
        for team_id in (game.away_team_id, game.home_team_id):
            full = team_rows.get((game_id, team_id, "full_game"))
            if full is None:
                continue
            evidence = historical_conversion_evidence.get((game_id, team_id))
            lineup = historical_lineups.get((game_id, team_id))
            if evidence is not None:
                lineup_ids = evidence.lineup_player_ids
                if lineup is not None and lineup[0] != lineup_ids:
                    raise ValueError("historical lineup and conversion evidence disagree")
                feature_as_of = max(full.feature_as_of, evidence.feature_as_of)
                source_hashes = tuple(sorted(
                    set(full.source_hashes) | set(evidence.source_sha256)
                ))
                reasons = _conversion_missing_reasons(evidence)
                values = (
                    evidence.top_six_extra_base_hit_density,
                    evidence.top_six_extra_base_hit_opportunities,
                    evidence.top_six_connected_pairs,
                    evidence.top_six_lineup_break_count,
                    evidence.top_six_adjacency_opportunities,
                    evidence.ground_ball_double_play_rate,
                    evidence.ground_ball_double_play_opportunities,
                    evidence.runner_advancement_rate,
                    evidence.runner_advancement_opportunities,
                    evidence.visual_players,
                    evidence.lineup_size,
                    evidence.effective_plate_appearances,
                    evidence.traffic_lift,
                    evidence.traffic_lift_opportunities,
                    evidence.damage_lift,
                    evidence.damage_lift_opportunities,
                    evidence.conversion_lift,
                    evidence.conversion_lift_opportunities,
                    evidence.top_six_extra_base_hit_prior,
                    evidence.top_six_adjacency_prior,
                    evidence.ground_ball_double_play_prior,
                    evidence.runner_advancement_prior,
                )
            elif lineup is None:
                lineup_ids: tuple[str, ...] = ()
                feature_as_of = full.feature_as_of
                source_hashes = full.source_hashes
                reasons = conversion_exclusion_reasons.get(
                    (game_id, team_id),
                    ("missing_historical_lineup",),
                )
                values = (None,) * 22
            else:
                lineup_ids, feature_as_of, lineup_sources = lineup
                feature_as_of = max(full.feature_as_of, feature_as_of)
                source_hashes = tuple(sorted(set(full.source_hashes) | set(lineup_sources)))
                reasons = (
                    "missing_conversion_lift",
                    "missing_damage_lift",
                    "missing_effective_plate_appearances",
                    "missing_ground_ball_double_play",
                    "missing_ground_ball_double_play_prior",
                    "missing_top_six_adjacency",
                    "missing_top_six_adjacency_prior",
                    "missing_top_six_xbh",
                    "missing_top_six_xbh_prior",
                    "missing_traffic_lift",
                    "missing_visual_coverage",
                )
                values = (
                    None, None, None, None, None, None, None, None, None,
                    None, 9, None, None, None, None, None, None, None,
                    None, None, None, None,
                )
            conversion_rows.append(ConversionSupportTrainingRow(
                "conversion-support-training-row.v2",
                game_id,
                game.game_date,
                game.scheduled_first_pitch,
                source_hashes,
                feature_as_of,
                game.label_available_at,
                reasons,
                team_id,
                lineup_ids,
                *values,
            ))
    return CalibrationGeneration(
        source_generation_id=source_pointer.generation_id,
        source_manifest_hash=source_pointer.manifest_hash,
        source_logical_schema_hash=str(
            source_pointer.manifest["logical_schema_hash"]
        ),
        base_dataset=source_dataset,
        first_five_rows=tuple(sorted(first_five_rows, key=_row_sort_key)),
        handoff_rows=tuple(sorted(handoff_rows, key=_row_sort_key)),
        conversion_rows=tuple(sorted(conversion_rows, key=_row_sort_key)),
        verified_source_sha256=verified,
        source_training_root=source_pointer.pointer_path.parent.resolve(strict=True),
        handoff_evidence_bindings=tuple(sorted(
            handoff_evidence_bindings,
            key=lambda value: (value.game_id, value.pitching_team_id),
        )),
        verified_handoff_evidence_anchors=tuple(sorted(
            verified_handoff_evidence_anchors,
            key=lambda value: (value.game_id, value.pitching_team_id),
        )),
        first_five_evidence_bindings=tuple(sorted(
            first_five_evidence_bindings,
            key=lambda value: (value.game_id, value.batting_team_id),
        )),
        verified_first_five_park_anchors=tuple(sorted(
            first_five_park_anchors.values(), key=lambda value: value.game_id,
        )),
    )


def _conversion_missing_reasons(
    evidence: HistoricalConversionEvidence,
) -> tuple[str, ...]:
    reasons: list[str] = []
    for name in ("traffic_lift", "damage_lift", "conversion_lift"):
        if (
            getattr(evidence, name) is None
            or not getattr(evidence, f"{name}_opportunities")
        ):
            reasons.append(f"missing_{name}")
    if (
        evidence.top_six_extra_base_hit_density is None
        or not evidence.top_six_extra_base_hit_opportunities
    ):
        reasons.append("missing_top_six_xbh")
    if evidence.top_six_extra_base_hit_prior is None:
        reasons.append("missing_top_six_xbh_prior")
    if any(
        value is None
        for value in (
            evidence.top_six_connected_pairs,
            evidence.top_six_lineup_break_count,
            evidence.top_six_adjacency_opportunities,
        )
    ):
        reasons.append("missing_top_six_adjacency")
    if evidence.top_six_adjacency_prior is None:
        reasons.append("missing_top_six_adjacency_prior")
    if (
        evidence.ground_ball_double_play_rate is None
        or not evidence.ground_ball_double_play_opportunities
    ):
        reasons.append("missing_ground_ball_double_play")
    if evidence.ground_ball_double_play_prior is None:
        reasons.append("missing_ground_ball_double_play_prior")
    if evidence.visual_players is None or evidence.visual_players <= 0:
        reasons.append("missing_visual_coverage")
    elif evidence.visual_players < RUN_CONVERSION_MINIMUM_VISUAL_PLAYERS:
        reasons.append("insufficient_visual_coverage")
    if (
        evidence.lineup_size != 9
        or evidence.effective_plate_appearances is None
        or evidence.effective_plate_appearances <= 0
    ):
        reasons.append("missing_effective_plate_appearances")
    return tuple(sorted(reasons))


def _common_arrow_fields() -> list[pa.Field]:
    strings = pa.list_(pa.field("element", pa.string(), nullable=True))
    return [
        pa.field("schema_version", pa.string(), nullable=False),
        pa.field("game_id", pa.string(), nullable=False),
        pa.field("game_date", pa.string(), nullable=False),
        pa.field("scheduled_first_pitch", pa.string(), nullable=False),
        pa.field("source_sha256", strings, nullable=False),
        pa.field("feature_as_of", pa.string(), nullable=False),
        pa.field("label_as_of", pa.string(), nullable=False),
        pa.field("exclusion_reasons", strings, nullable=False),
    ]


def _calibration_arrow_schemas(
    logical_schema_version: str = CALIBRATION_LOGICAL_SCHEMA_VERSION,
) -> dict[str, pa.Schema]:
    common = _common_arrow_fields()
    strings = pa.list_(pa.field("element", pa.string(), nullable=True))
    conversion_fields = [
        pa.field("batting_team_id", pa.string(), nullable=False),
        pa.field("lineup_player_ids", strings, nullable=False),
    ]
    if logical_schema_version == CALIBRATION_LOGICAL_SCHEMA_VERSION:
        conversion_fields.extend([
            pa.field("traffic_lift", pa.float64(), nullable=True),
            pa.field("traffic_lift_opportunities", pa.int64(), nullable=True),
            pa.field("damage_lift", pa.float64(), nullable=True),
            pa.field("damage_lift_opportunities", pa.int64(), nullable=True),
            pa.field("conversion_lift", pa.float64(), nullable=True),
            pa.field("conversion_lift_opportunities", pa.int64(), nullable=True),
        ])
    elif logical_schema_version != LEGACY_CALIBRATION_LOGICAL_SCHEMA_VERSION:
        raise ValueError("calibration logical schema version is invalid")
    conversion_fields.extend([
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
    ])
    if logical_schema_version == CALIBRATION_LOGICAL_SCHEMA_VERSION:
        conversion_fields.extend([
            pa.field("top_six_extra_base_hit_prior", pa.float64(), nullable=True),
            pa.field("top_six_adjacency_prior", pa.float64(), nullable=True),
            pa.field("ground_ball_double_play_prior", pa.float64(), nullable=True),
            pa.field("runner_advancement_prior", pa.float64(), nullable=True),
        ])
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
        "conversion-support-training": pa.schema([*common, *conversion_fields]),
    }


def _schema_hash(schema: pa.Schema) -> str:
    return "sha256:" + hashlib.sha256(schema.serialize().to_pybytes()).hexdigest()


def _write_calibration_table(
    descriptor: int,
    rows: Sequence[CalibrationTrainingRow],
    schema: pa.Schema,
) -> int:
    return write_parquet_descriptor(
        descriptor, [row.to_dict() for row in rows], schema,
    )


def _manifest_identity(manifest: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in manifest.items() if key != "generation_id"}


@dataclass(frozen=True)
class CalibrationPublication:
    generation_id: str
    manifest_hash: str
    manifest_path: Path


def _json_from_descriptor(data: bytes, label: str) -> dict[str, Any]:
    try:
        value = json.loads(
            data.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_json_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
        raise ValueError(f"invalid {label} JSON: {error}") from error
    _validate_finite_json(value)
    if type(value) is not dict:
        raise ValueError(f"{label} must be an object")
    return value


def _verify_directory_entry(parent_fd: int, name: str, descriptor: int) -> None:
    opened = os.fstat(descriptor)
    try:
        current = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError as error:
        raise ValueError("calibration directory changed during secure read") from error
    if (
        not stat.S_ISDIR(current.st_mode)
        or (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino)
    ):
        raise ValueError("calibration directory changed during secure read")


class _OpenedCalibrationGeneration:
    def __init__(
        self,
        root_handle: RootHandle,
        display_root: Path,
        *,
        generation_id: str | None = None,
        expected_manifest_hash: str | None = None,
        use_current: bool = False,
        current_pointer_bytes: bytes | None = None,
        manifest_snapshot_bytes: bytes | None = None,
    ):
        self.root_handle = root_handle
        self.root = display_root
        self.descriptors: list[int] = []
        self.files: dict[str, int] = {}
        self.pointer_fd: int | None = None
        self.manifest_fd: int | None = None
        try:
            root_handle.verify()
            if use_current:
                if current_pointer_bytes is None:
                    self.pointer_fd = self._keep(_open_secure_regular_at(
                        root_handle.root_fd, CALIBRATION_CURRENT,
                    ))
                    if (
                        os.fstat(self.pointer_fd).st_size
                        > MAX_CALIBRATION_POINTER_BYTES
                    ):
                        raise ValueError(
                            "calibration current pointer exceeds size limit"
                        )
                    pointer_bytes = _read_open_descriptor(
                        self.pointer_fd, MAX_CALIBRATION_POINTER_BYTES,
                    )
                else:
                    if type(current_pointer_bytes) is not bytes:
                        raise ValueError(
                            "calibration current pointer snapshot must be bytes"
                        )
                    pointer_bytes = current_pointer_bytes
                pointer = _parse_calibration_pointer_bytes(pointer_bytes)
                generation_id = pointer["generation_id"]
                expected_manifest_hash = pointer["manifest_hash"]
                if self.pointer_fd is not None:
                    _verify_open_entry(
                        root_handle.root_fd,
                        CALIBRATION_CURRENT,
                        self.pointer_fd,
                    )
            if type(generation_id) is not str or not _GENERATION_ID.fullmatch(generation_id):
                raise ValueError("calibration generation_id is invalid")
            if (
                expected_manifest_hash is not None
                and (
                    type(expected_manifest_hash) is not str
                    or not _SHA256.fullmatch(expected_manifest_hash)
                )
            ):
                raise ValueError("calibration manifest hash is invalid")
            self.generation_id = generation_id
            self.expected_manifest_hash = expected_manifest_hash
            self.generations_fd = self._keep(_open_secure_directory_at(
                root_handle.root_fd, "generations",
            ))
            self.generation_fd = self._keep(_open_secure_directory_at(
                self.generations_fd, generation_id,
            ))
            self.manifest_fd = self._keep(_open_secure_regular_at(
                self.generation_fd, CALIBRATION_MANIFEST,
            ))
            opened_manifest_bytes = _read_open_descriptor(
                self.manifest_fd, MAX_JSON_BYTES,
            )
            if manifest_snapshot_bytes is not None:
                if type(manifest_snapshot_bytes) is not bytes:
                    raise ValueError(
                        "calibration manifest snapshot must be bytes"
                    )
                if opened_manifest_bytes != manifest_snapshot_bytes:
                    raise ValueError(
                        "calibration manifest changed after input snapshot"
                    )
                self.manifest_bytes = manifest_snapshot_bytes
            else:
                self.manifest_bytes = opened_manifest_bytes
            self.manifest_hash = "sha256:" + hashlib.sha256(
                self.manifest_bytes
            ).hexdigest()
            if (
                expected_manifest_hash is not None
                and self.manifest_hash != expected_manifest_hash
            ):
                raise ValueError("calibration manifest hash mismatch")
            _verify_open_entry(
                self.generation_fd, CALIBRATION_MANIFEST, self.manifest_fd,
            )
            self.manifest = _json_from_descriptor(
                self.manifest_bytes, "calibration manifest",
            )
            if set(self.manifest) != _CALIBRATION_MANIFEST_FIELDS:
                raise ValueError("calibration manifest fields are invalid")
            self.logical_schema_version = self.manifest.get(
                "logical_schema_version"
            )
            self.calibration_files = _calibration_files_for_version(
                self.logical_schema_version
            )
            expected_calibration_files = _expected_calibration_files(
                self.logical_schema_version
            )
            file_hashes = self.manifest.get("file_hashes")
            if (
                type(file_hashes) is not dict
                or len(file_hashes) != len(expected_calibration_files)
                or _BASE_MANIFEST_COPY not in file_hashes
            ):
                raise ValueError("calibration file_hashes are invalid")
            base_digest = file_hashes[_BASE_MANIFEST_COPY]
            if type(base_digest) is not str or not _SHA256.fullmatch(base_digest):
                raise ValueError("calibration base manifest hash is invalid")
            base_descriptor = self._keep(_open_secure_regular_at(
                self.generation_fd, _BASE_MANIFEST_COPY,
            ))
            if os.fstat(base_descriptor).st_size > MAX_JSON_BYTES:
                raise ValueError("calibration base manifest exceeds size limit")
            if _hash_open_descriptor(base_descriptor) != base_digest:
                raise ValueError("calibration base manifest hash mismatch")
            _verify_open_entry(
                self.generation_fd, _BASE_MANIFEST_COPY, base_descriptor,
            )
            self.files[_BASE_MANIFEST_COPY] = base_descriptor
            base_bytes = _read_open_descriptor(base_descriptor, MAX_JSON_BYTES)
            base_manifest = _json_from_descriptor(
                base_bytes, "base training manifest",
            )
            base_hashes = base_manifest.get("file_hashes")
            if (
                set(base_manifest) != _V3_MANIFEST_FIELDS
                or base_bytes != _canonical_bytes(base_manifest) + b"\n"
                or type(base_hashes) is not dict
                or set(base_hashes) != set(TRAINING_GENERATION_FILES)
                or set(file_hashes) != expected_calibration_files
                or any(
                    file_hashes.get(filename) != digest
                    for filename, digest in base_hashes.items()
                )
            ):
                raise ValueError("calibration file_hashes do not match fixed generation files")
            for filename in sorted(
                expected_calibration_files - {_BASE_MANIFEST_COPY}
            ):
                digest = file_hashes[filename]
                if (
                    type(digest) is not str
                    or not _SHA256.fullmatch(digest)
                ):
                    raise ValueError("calibration file hash entry is invalid")
                descriptor = self._keep(_open_secure_regular_at(
                    self.generation_fd, filename,
                ))
                maximum = (
                    MAX_PARQUET_FILE_BYTES
                    if filename.endswith(".parquet")
                    else MAX_JSON_BYTES
                )
                if os.fstat(descriptor).st_size > maximum:
                    raise ValueError("calibration generation file exceeds size limit")
                if _hash_open_descriptor(descriptor) != digest:
                    raise ValueError(f"calibration file hash mismatch: {filename}")
                _verify_open_entry(self.generation_fd, filename, descriptor)
                self.files[filename] = descriptor
            _verify_directory_entry(
                self.generations_fd, self.generation_id, self.generation_fd,
            )
            root_handle.verify()
            self.manifest_path = (
                display_root / "generations" / generation_id / CALIBRATION_MANIFEST
            )
        except TrainingStoreError as error:
            self.close()
            raise ValueError(str(error)) from error
        except BaseException:
            self.close()
            raise

    def _keep(self, descriptor: int) -> int:
        self.descriptors.append(descriptor)
        return descriptor

    def verify(self) -> None:
        try:
            if self.pointer_fd is not None:
                _verify_open_entry(
                    self.root_handle.root_fd,
                    CALIBRATION_CURRENT,
                    self.pointer_fd,
                )
            if self.manifest_fd is not None:
                _verify_open_entry(
                    self.generation_fd,
                    CALIBRATION_MANIFEST,
                    self.manifest_fd,
                )
            for filename, descriptor in self.files.items():
                _verify_open_entry(self.generation_fd, filename, descriptor)
            _verify_directory_entry(
                self.generations_fd, self.generation_id, self.generation_fd,
            )
            self.root_handle.verify()
        except TrainingStoreError as error:
            raise ValueError(str(error)) from error

    def consumed_files(self) -> tuple[VerifiedFirstFiveTrustFile, ...]:
        records = [self._file_record(
            self.manifest_path,
            self.manifest_fd,
            self.manifest_hash,
        )]
        for filename, descriptor in sorted(self.files.items()):
            records.append(self._file_record(
                self.root / "generations" / self.generation_id / filename,
                descriptor,
                self.manifest["file_hashes"][filename],
            ))
        return tuple(records)

    @staticmethod
    def _file_record(
        path: Path,
        descriptor: int | None,
        digest: str,
    ) -> VerifiedFirstFiveTrustFile:
        if descriptor is None:
            raise ValueError("calibration consumed input descriptor is missing")
        info = os.fstat(descriptor)
        return VerifiedFirstFiveTrustFile(
            path=path.absolute(),
            sha256=digest,
            size=info.st_size,
            device=info.st_dev,
            inode=info.st_ino,
        )

    def close(self) -> None:
        for descriptor in reversed(getattr(self, "descriptors", ())):
            try:
                os.close(descriptor)
            except OSError:
                pass
        self.descriptors = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.close()


def _calibration_reader_hook(opened: _OpenedCalibrationGeneration) -> None:
    """Synchronization point for deterministic descriptor replacement tests."""


def _calibration_publication_hook(stage: str, root_handle: RootHandle) -> None:
    """Synchronization point for deterministic publication replacement tests."""


def _preflight_transaction_hook(stage: str, report: Mapping[str, Any]) -> None:
    """Synchronization point for deterministic preflight transaction tests."""


def _validate_output_root_separation(
    output_root: str | os.PathLike[str],
    source_training_root: Path | None,
) -> Path:
    if source_training_root is None:
        raise ValueError("calibration generation is missing its source training root")
    output = Path(os.path.abspath(os.fspath(output_root)))
    if output.is_symlink() or (output.exists() and not output.is_dir()):
        raise ValueError("calibration output root must be a non-symlink directory")
    resolved_output = output.resolve(strict=False)
    resolved_source = source_training_root.resolve(strict=True)
    if (
        resolved_output == resolved_source
        or resolved_output in resolved_source.parents
        or resolved_source in resolved_output.parents
    ):
        raise ValueError("calibration output root must be separate from source training root")
    return output


def _validate_report_path_separation(
    output: str | os.PathLike[str],
    source_training_root: Path,
    output_generation_root: str | os.PathLike[str],
) -> Path:
    report_path = Path(os.path.abspath(os.fspath(output)))
    if report_path.is_symlink():
        raise ValueError("calibration report path must not be a symlink")
    resolved_report = report_path.resolve(strict=False)
    resolved_source = source_training_root.resolve(strict=True)
    if resolved_report == resolved_source or resolved_source in resolved_report.parents:
        raise ValueError("calibration report path must be outside source training root")
    generation_root = Path(
        os.path.abspath(os.fspath(output_generation_root))
    ).resolve(strict=False)
    if (
        resolved_report == generation_root
        or generation_root in resolved_report.parents
    ):
        raise ValueError("calibration report path must be outside output generation root")
    return report_path


def _commit_calibration_pointer(
    root: Path,
    publication: CalibrationPublication,
) -> CalibrationPublication:
    raise TrainingStoreError(
        "calibration current may only be updated by calibration preflight"
    )


def _read_optional_calibration_pointer(root_handle: RootHandle) -> bytes | None:
    try:
        descriptor = _open_secure_regular_at(
            root_handle.root_fd, CALIBRATION_CURRENT,
        )
    except FileNotFoundError:
        return None
    try:
        if os.fstat(descriptor).st_size > MAX_CALIBRATION_POINTER_BYTES:
            raise ValueError("calibration current pointer exceeds size limit")
        data = _read_open_descriptor(
            descriptor, MAX_CALIBRATION_POINTER_BYTES,
        )
        _parse_calibration_pointer_bytes(data)
        _verify_open_entry(
            root_handle.root_fd, CALIBRATION_CURRENT, descriptor,
        )
        return data
    finally:
        os.close(descriptor)


def _parse_calibration_pointer_bytes(data: bytes) -> dict[str, str]:
    if len(data) > MAX_CALIBRATION_POINTER_BYTES:
        raise ValueError("calibration current pointer exceeds size limit")
    pointer = _json_from_descriptor(data, "calibration current pointer")
    if (
        set(pointer) != {"generation_id", "manifest_hash"}
        or type(pointer["generation_id"]) is not str
        or not _GENERATION_ID.fullmatch(pointer["generation_id"])
        or type(pointer["manifest_hash"]) is not str
        or not _SHA256.fullmatch(pointer["manifest_hash"])
        or data != _canonical_bytes(pointer) + b"\n"
    ):
        raise ValueError("calibration current pointer is invalid")
    return pointer


def _write_regular_bytes(parent_fd: int, name: str, data: bytes) -> None:
    descriptor = _open_secure_regular_at(
        parent_fd, name, write=True, create_exclusive=True,
    )
    try:
        offset = 0
        while offset < len(data):
            written = os.write(descriptor, data[offset:])
            if written <= 0:
                raise OSError(f"short write for {name}")
            offset += written
        os.fsync(descriptor)
        _verify_open_entry(parent_fd, name, descriptor)
    finally:
        os.close(descriptor)


@dataclass
class _AnchoredReportTarget:
    path: Path
    parent: RootHandle
    name: str

    def verify(self) -> None:
        self.parent.verify()

    def close(self) -> None:
        self.parent.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.close()


def _open_anchored_report_target(
    path: Path,
    *,
    create_parent: bool = True,
) -> _AnchoredReportTarget:
    if not path.name or path.name in {".", ".."} or os.sep in path.name:
        raise ValueError("calibration report filename is invalid")
    try:
        parent = _open_secure_root_handle(path.parent, create=create_parent)
    except TrainingStoreError as error:
        raise ValueError(str(error)) from error
    try:
        name_limit = os.fpathconf(parent.root_fd, "PC_NAME_MAX")
        if name_limit >= 0 and len(os.fsencode(path.name)) > name_limit:
            raise ValueError("calibration report filename exceeds filesystem limit")
    except BaseException:
        parent.close()
        raise
    return _AnchoredReportTarget(parent.path / path.name, parent, path.name)


def _bounded_internal_name(prefix: str, target_name: str) -> str:
    digest = hashlib.sha256(os.fsencode(target_name)).hexdigest()[:24]
    return (
        f".{prefix}-{digest}-{os.getpid():x}-{time.time_ns():x}-"
        f"{next(_INTERNAL_NAME_COUNTER):x}"
    )


def _report_transaction_name(report_name: str) -> str:
    digest = hashlib.sha256(os.fsencode(report_name)).hexdigest()
    return f"{_PREFLIGHT_JOURNAL_PREFIX}{digest}{_PREFLIGHT_JOURNAL_SUFFIX}"


def _read_optional_anchored_bytes(
    parent: RootHandle,
    name: str,
    *,
    maximum: int,
) -> bytes | None:
    parent.verify()
    try:
        descriptor = _open_secure_regular_at(parent.root_fd, name)
    except FileNotFoundError:
        return None
    try:
        data = _read_open_descriptor(descriptor, maximum)
        _verify_open_entry(parent.root_fd, name, descriptor)
        parent.verify()
        return data
    finally:
        os.close(descriptor)


def _replace_anchored_bytes(
    parent: RootHandle,
    name: str,
    data: bytes,
) -> None:
    temporary = _bounded_internal_name("calibration-tmp", name)
    try:
        _write_regular_bytes(parent.root_fd, temporary, data)
        parent.verify()
        try:
            current = _open_secure_regular_at(parent.root_fd, name)
        except FileNotFoundError:
            current = None
        if current is not None:
            try:
                _verify_open_entry(parent.root_fd, name, current)
            finally:
                os.close(current)
        parent.verify()
        os.rename(
            temporary,
            name,
            src_dir_fd=parent.root_fd,
            dst_dir_fd=parent.root_fd,
        )
        os.fsync(parent.root_fd)
        descriptor = _open_secure_regular_at(parent.root_fd, name)
        try:
            if _read_open_descriptor(descriptor, max(len(data), 1)) != data:
                raise ValueError("anchored publication content mismatch")
            _verify_open_entry(parent.root_fd, name, descriptor)
        finally:
            os.close(descriptor)
        parent.verify()
    except TrainingStoreError as error:
        raise ValueError(str(error)) from error
    finally:
        try:
            os.unlink(temporary, dir_fd=parent.root_fd)
        except FileNotFoundError:
            pass


def _restore_anchored_bytes(
    parent: RootHandle,
    name: str,
    previous: bytes | None,
) -> None:
    if previous is not None:
        _replace_anchored_bytes(parent, name, previous)
        return
    parent.verify()
    try:
        os.unlink(name, dir_fd=parent.root_fd)
        os.fsync(parent.root_fd)
    except FileNotFoundError:
        pass
    parent.verify()


def _sha256_bytes(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _encoded_previous(value: bytes | None) -> dict[str, str] | None:
    if value is None:
        return None
    return {
        "content_base64": base64.b64encode(value).decode("ascii"),
        "sha256": _sha256_bytes(value),
    }


def _decoded_previous(
    value: Any,
    label: str,
    *,
    maximum: int,
) -> bytes | None:
    if value is None:
        return None
    if type(value) is not dict or set(value) != {"content_base64", "sha256"}:
        raise ValueError(f"incomplete calibration transaction has invalid {label}")
    digest = value["sha256"]
    encoded = value["content_base64"]
    if type(digest) is not str or not _SHA256.fullmatch(digest) or type(encoded) is not str:
        raise ValueError(f"incomplete calibration transaction has invalid {label}")
    try:
        data = base64.b64decode(encoded, validate=True)
    except (ValueError, UnicodeEncodeError) as error:
        raise ValueError(
            f"incomplete calibration transaction has invalid {label}"
        ) from error
    if _sha256_bytes(data) != digest:
        raise ValueError(f"incomplete calibration transaction has invalid {label}")
    if len(data) > maximum:
        raise ValueError(f"incomplete calibration transaction has oversized {label}")
    return data


def _encoded_expected(value: bytes | None, digest: str | None) -> Any:
    if digest is None:
        return None
    if value is not None and _sha256_bytes(value) == digest:
        return _encoded_previous(value)
    return {"content_base64": None, "sha256": digest}


def _decoded_expected(
    value: Any,
    label: str,
    *,
    maximum: int,
    require_content: bool,
) -> tuple[bytes | None, str | None]:
    if value is None:
        return None, None
    if type(value) is not dict or set(value) != {"content_base64", "sha256"}:
        raise ValueError(f"incomplete calibration transaction has invalid {label}")
    digest = value["sha256"]
    encoded = value["content_base64"]
    if type(digest) is not str or not _SHA256.fullmatch(digest):
        raise ValueError(f"incomplete calibration transaction has invalid {label}")
    if encoded is None:
        if require_content:
            raise ValueError(f"incomplete calibration transaction has invalid {label}")
        return None, digest
    if type(encoded) is not str:
        raise ValueError(f"incomplete calibration transaction has invalid {label}")
    try:
        data = base64.b64decode(encoded, validate=True)
    except (ValueError, UnicodeEncodeError) as error:
        raise ValueError(
            f"incomplete calibration transaction has invalid {label}"
        ) from error
    if len(data) > maximum or _sha256_bytes(data) != digest:
        raise ValueError(f"incomplete calibration transaction has invalid {label}")
    return data, digest


def _replace_calibration_pointer(
    root_handle: RootHandle,
    data: bytes,
    *,
    invoke_hook: bool = True,
) -> None:
    temporary = f".current-{os.getpid()}-{time.time_ns()}"
    try:
        _write_regular_bytes(root_handle.root_fd, temporary, data)
        if invoke_hook:
            _calibration_publication_hook("before_pointer", root_handle)
        root_handle.verify()
        os.rename(
            temporary,
            CALIBRATION_CURRENT,
            src_dir_fd=root_handle.root_fd,
            dst_dir_fd=root_handle.root_fd,
        )
        os.fsync(root_handle.root_fd)
        if invoke_hook:
            _calibration_publication_hook("after_pointer", root_handle)
        root_handle.verify()
    finally:
        try:
            os.unlink(temporary, dir_fd=root_handle.root_fd)
        except FileNotFoundError:
            pass


def _restore_calibration_pointer(
    root_handle: RootHandle,
    previous: bytes | None,
) -> None:
    if previous is None:
        try:
            os.unlink(CALIBRATION_CURRENT, dir_fd=root_handle.root_fd)
            os.fsync(root_handle.root_fd)
        except FileNotFoundError:
            pass
    else:
        _replace_calibration_pointer(
            root_handle, previous, invoke_hook=False,
        )


def _remove_anchored_entry(parent: RootHandle, name: str) -> None:
    parent.verify()
    try:
        os.unlink(name, dir_fd=parent.root_fd)
        os.fsync(parent.root_fd)
    except FileNotFoundError:
        pass
    parent.verify()


def _normalized_transaction_path(path: str | os.PathLike[str]) -> str:
    value = os.path.normcase(os.path.normpath(os.fspath(path)))
    return unicodedata.normalize("NFC", value).casefold()


def _validate_owned_authority(handle: RootHandle, label: str) -> None:
    handle.verify()
    info = os.fstat(handle.root_fd)
    if info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise ValueError(f"{label} ownership or mode is invalid")


def _calibration_preflight_coordinator_root() -> Path:
    repository = Path(__file__).resolve().parents[2]
    environment = dict(os.environ)
    for name in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE"):
        environment.pop(name, None)
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=repository,
            env=environment,
            text=True,
            capture_output=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError) as error:
        raise ValueError("cannot resolve calibration coordinator authority") from error
    common_path = Path(completed.stdout.strip())
    if not common_path.is_absolute():
        common_path = repository / common_path
    try:
        common_handle = _open_secure_root_handle(common_path)
    except TrainingStoreError as error:
        raise ValueError("calibration coordinator authority is unsafe") from error
    try:
        _validate_owned_authority(common_handle, "Git common directory")
        return common_handle.path
    finally:
        common_handle.close()


@contextmanager
def _coordinator_publication_lock(
    root: str | os.PathLike[str],
) -> Iterator[RootHandle]:
    handle = _open_secure_root_handle(root, create=True)
    descriptor: int | None = None
    try:
        _validate_owned_authority(handle, "calibration preflight coordinator")
        try:
            descriptor = _open_secure_regular_at(
                handle.root_fd, _COORDINATOR_LOCK, write=True,
            )
        except FileNotFoundError:
            try:
                descriptor = _open_secure_regular_at(
                    handle.root_fd,
                    _COORDINATOR_LOCK,
                    write=True,
                    create_exclusive=True,
                )
            except FileExistsError:
                descriptor = _open_secure_regular_at(
                    handle.root_fd, _COORDINATOR_LOCK, write=True,
                )
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        _verify_open_entry(handle.root_fd, _COORDINATOR_LOCK, descriptor)
        handle.verify()
        yield handle
        _verify_open_entry(handle.root_fd, _COORDINATOR_LOCK, descriptor)
        handle.verify()
    finally:
        if descriptor is not None:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            finally:
                os.close(descriptor)
        handle.close()


def _read_coordinator_transaction(
    coordinator: RootHandle,
) -> tuple[dict[str, Any], bytes] | None:
    try:
        data = _read_optional_anchored_bytes(
            coordinator,
            _COORDINATOR_TRANSACTION,
            maximum=MAX_CALIBRATION_TRANSACTION_BYTES,
        )
    except (OSError, TrainingStoreError) as error:
        raise ValueError(
            "calibration preflight coordinator is inaccessible"
        ) from error
    if data is None:
        return None
    try:
        value = _json_from_descriptor(
            data, "calibration preflight coordinator transaction",
        )
    except ValueError as error:
        raise ValueError(
            "incomplete calibration preflight transaction is invalid"
        ) from error
    fields = {
        "schema_version",
        "updates_pointer",
        "generation_id",
        "manifest_hash",
        "generation_root",
        "generation_root_normalized",
        "generation_root_device",
        "generation_root_inode",
        "report_parent",
        "report_name",
        "report_target_normalized",
        "report_parent_device",
        "report_parent_inode",
        "previous_report",
        "previous_pointer",
        "new_report",
        "new_pointer",
        "new_report_hash",
        "new_pointer_hash",
        "legacy_kind",
    }
    if type(value) is not dict:
        raise ValueError("incomplete calibration preflight transaction is invalid")
    valid_publication = (
        value.get("updates_pointer") is True
        and type(value.get("generation_id")) is str
        and bool(_GENERATION_ID.fullmatch(value["generation_id"]))
        and type(value.get("manifest_hash")) is str
        and bool(_SHA256.fullmatch(value["manifest_hash"]))
        and type(value.get("new_pointer_hash")) is str
        and bool(_SHA256.fullmatch(value["new_pointer_hash"]))
    )
    valid_report_only = (
        value.get("updates_pointer") is False
        and value.get("generation_id") is None
        and value.get("manifest_hash") is None
        and (
            value.get("new_pointer_hash") is None
            or (
                type(value.get("new_pointer_hash")) is str
                and bool(_SHA256.fullmatch(value["new_pointer_hash"]))
            )
        )
    )
    if (
        set(value) != fields
        or data != _canonical_bytes(value) + b"\n"
        or value["schema_version"] != _COORDINATOR_TRANSACTION_SCHEMA
        or not (valid_publication or valid_report_only)
        or type(value["generation_root"]) is not str
        or not os.path.isabs(value["generation_root"])
        or value["generation_root_normalized"]
        != _normalized_transaction_path(value["generation_root"])
        or type(value["generation_root_device"]) is not int
        or value["generation_root_device"] < 0
        or type(value["generation_root_inode"]) is not int
        or value["generation_root_inode"] < 0
        or type(value["report_parent"]) is not str
        or not os.path.isabs(value["report_parent"])
        or type(value["report_name"]) is not str
        or not value["report_name"]
        or value["report_name"] in {".", ".."}
        or os.sep in value["report_name"]
        or value["report_target_normalized"]
        != _normalized_transaction_path(
            Path(value["report_parent"]) / value["report_name"]
        )
        or type(value["report_parent_device"]) is not int
        or value["report_parent_device"] < 0
        or type(value["report_parent_inode"]) is not int
        or value["report_parent_inode"] < 0
        or type(value["new_report_hash"]) is not str
        or not _SHA256.fullmatch(value["new_report_hash"])
        or not (
            value["legacy_kind"] is None
            or type(value["legacy_kind"]) is str
        )
        or value["legacy_kind"] not in {
            None, "root-v1", "report-marker-v1", "report-only-v1",
        }
    ):
        raise ValueError("incomplete calibration preflight transaction is invalid")
    previous_report = _decoded_previous(
        value["previous_report"],
        "previous report",
        maximum=MAX_CALIBRATION_REPORT_BYTES,
    )
    previous_pointer = _decoded_previous(
        value["previous_pointer"],
        "previous pointer",
        maximum=MAX_CALIBRATION_POINTER_BYTES,
    )
    if previous_pointer is not None:
        _parse_calibration_pointer_bytes(previous_pointer)
    require_new_content = value["legacy_kind"] is None
    _new_report, new_report_hash = _decoded_expected(
        value["new_report"],
        "new report",
        maximum=MAX_CALIBRATION_REPORT_BYTES,
        require_content=require_new_content,
    )
    _new_pointer, new_pointer_hash = _decoded_expected(
        value["new_pointer"],
        "new pointer",
        maximum=MAX_CALIBRATION_POINTER_BYTES,
        require_content=(
            require_new_content and value["new_pointer_hash"] is not None
        ),
    )
    if (
        new_report_hash != value["new_report_hash"]
        or new_pointer_hash != value["new_pointer_hash"]
    ):
        raise ValueError("incomplete calibration preflight transaction is invalid")
    if _new_pointer is not None:
        parsed_pointer = _parse_calibration_pointer_bytes(_new_pointer)
        if value["updates_pointer"] and (
            parsed_pointer["generation_id"] != value["generation_id"]
            or parsed_pointer["manifest_hash"] != value["manifest_hash"]
        ):
            raise ValueError("incomplete calibration preflight transaction is invalid")
    if not value["updates_pointer"]:
        expected = None if previous_pointer is None else _sha256_bytes(previous_pointer)
        if value["new_pointer_hash"] != expected:
            raise ValueError("incomplete calibration preflight transaction is invalid")
    return value, data


def _write_coordinator_transaction(
    coordinator: RootHandle,
    transaction: Mapping[str, Any],
) -> tuple[dict[str, Any], bytes]:
    if _read_coordinator_transaction(coordinator) is not None:
        raise ValueError("incomplete calibration preflight transaction exists")
    data = _canonical_bytes(dict(transaction)) + b"\n"
    if len(data) > MAX_CALIBRATION_TRANSACTION_BYTES:
        raise ValueError("calibration preflight transaction exceeds size limit")
    try:
        _replace_anchored_bytes(coordinator, _COORDINATOR_TRANSACTION, data)
    except (OSError, TrainingStoreError) as error:
        raise ValueError(
            "calibration preflight coordinator is inaccessible"
        ) from error
    parsed = _read_coordinator_transaction(coordinator)
    if parsed is None or parsed[1] != data:
        raise ValueError("calibration preflight transaction publication failed")
    return parsed


def _transaction_state_hash(value: bytes | None) -> str | None:
    return None if value is None else _sha256_bytes(value)


def _verify_transaction_authorities(
    transaction: Mapping[str, Any],
    root_handle: RootHandle,
    report_target: _AnchoredReportTarget,
) -> None:
    root_handle.verify()
    report_target.verify()
    root_info = os.fstat(root_handle.root_fd)
    report_parent_info = os.fstat(report_target.parent.root_fd)
    if (
        _normalized_transaction_path(transaction["generation_root"])
        != _normalized_transaction_path(root_handle.path)
        or transaction["generation_root_device"] != root_info.st_dev
        or transaction["generation_root_inode"] != root_info.st_ino
    ):
        raise ValueError(
            "incomplete calibration preflight transaction generation root identity changed"
        )
    if (
        transaction["report_parent_device"] != report_parent_info.st_dev
        or transaction["report_parent_inode"] != report_parent_info.st_ino
        or _normalized_transaction_path(
            Path(transaction["report_parent"]) / transaction["report_name"]
        )
        != _normalized_transaction_path(report_target.path)
    ):
        raise ValueError(
            "incomplete calibration preflight transaction report parent identity changed"
        )


def _remove_legacy_transaction_entries(
    transaction: Mapping[str, Any],
    root_handle: RootHandle,
    report_target: _AnchoredReportTarget,
) -> None:
    kind = transaction["legacy_kind"]
    if kind in {"root-v1", "report-marker-v1"}:
        _remove_anchored_entry(root_handle, _PREFLIGHT_TRANSACTION)
    if kind in {"report-marker-v1", "report-only-v1"}:
        _remove_anchored_entry(
            report_target.parent, _report_transaction_name(report_target.name),
        )


def _recover_preflight_transaction_opened(
    coordinator: RootHandle,
    root_handle: RootHandle,
    report_target: _AnchoredReportTarget,
) -> None:
    transaction = _read_coordinator_transaction(coordinator)
    if transaction is None:
        return
    value, _data = transaction
    _verify_transaction_authorities(value, root_handle, report_target)
    previous_report = _decoded_previous(
        value["previous_report"],
        "previous report",
        maximum=MAX_CALIBRATION_REPORT_BYTES,
    )
    previous_pointer = _decoded_previous(
        value["previous_pointer"],
        "previous pointer",
        maximum=MAX_CALIBRATION_POINTER_BYTES,
    )
    current_report = _read_optional_anchored_bytes(
        report_target.parent,
        report_target.name,
        maximum=MAX_CALIBRATION_REPORT_BYTES,
    )
    current_pointer = _read_optional_calibration_pointer(root_handle)
    if _transaction_state_hash(current_report) not in {
        _transaction_state_hash(previous_report), value["new_report_hash"],
    } or _transaction_state_hash(current_pointer) not in {
        _transaction_state_hash(previous_pointer), value["new_pointer_hash"],
    }:
        raise ValueError(
            "incomplete calibration preflight transaction state is inconsistent"
        )
    try:
        _restore_anchored_bytes(
            report_target.parent, report_target.name, previous_report,
        )
        _restore_calibration_pointer(root_handle, previous_pointer)
        if (
            _read_optional_anchored_bytes(
                report_target.parent,
                report_target.name,
                maximum=MAX_CALIBRATION_REPORT_BYTES,
            ) != previous_report
            or _read_optional_calibration_pointer(root_handle) != previous_pointer
        ):
            raise ValueError("calibration preflight recovery verification failed")
        _remove_legacy_transaction_entries(value, root_handle, report_target)
        try:
            _remove_anchored_entry(coordinator, _COORDINATOR_TRANSACTION)
        except (OSError, TrainingStoreError) as error:
            raise ValueError(
                "calibration preflight coordinator is inaccessible"
            ) from error
    except Exception as error:
        raise ValueError(
            "incomplete calibration preflight transaction could not be recovered"
        ) from error


def _recover_global_preflight_transaction(coordinator: RootHandle) -> None:
    transaction = _read_coordinator_transaction(coordinator)
    if transaction is None:
        return
    value, _data = transaction
    report_path = Path(value["report_parent"]) / value["report_name"]
    try:
        report_target = _open_anchored_report_target(
            report_path, create_parent=False,
        )
    except (OSError, TrainingStoreError, ValueError) as error:
        raise ValueError(
            "incomplete calibration preflight transaction report parent identity changed"
        ) from error
    with report_target:
        try:
            with _secure_publication_lock(
                Path(value["generation_root"]), create=False,
            ) as root_handle:
                _recover_preflight_transaction_opened(
                    coordinator, root_handle, report_target,
                )
        except TrainingStoreError as error:
            raise ValueError(
                "incomplete calibration preflight transaction generation root "
                "identity changed"
            ) from error


_COORDINATOR_CONTEXT_KEY = object()


class _CalibrationCoordinatorContext:
    __slots__ = ("coordinator", "_key", "_active")

    def __init__(self, coordinator: RootHandle, key: object):
        if key is not _COORDINATOR_CONTEXT_KEY:
            raise TypeError("calibration coordinator context is internal")
        self.coordinator = coordinator
        self._key = key
        self._active = True


def _require_coordinator_context(
    context: _CalibrationCoordinatorContext,
) -> RootHandle:
    if (
        type(context) is not _CalibrationCoordinatorContext
        or context._key is not _COORDINATOR_CONTEXT_KEY
        or context._active is not True
    ):
        raise ValueError("authenticated calibration coordinator context is required")
    context.coordinator.verify()
    return context.coordinator


@contextmanager
def _calibration_coordinator(
    *, recover: bool,
) -> Iterator[_CalibrationCoordinatorContext]:
    try:
        lock = _coordinator_publication_lock(
            _calibration_preflight_coordinator_root(),
        )
        coordinator = lock.__enter__()
        try:
            _validate_owned_authority(
                coordinator, "calibration preflight coordinator",
            )
            if recover:
                _recover_global_preflight_transaction(coordinator)
            elif _read_coordinator_transaction(coordinator) is not None:
                raise ValueError(
                    "incomplete calibration preflight transaction exists"
                )
        except BaseException:
            lock.__exit__(*sys.exc_info())
            raise
    except (OSError, TrainingStoreError) as error:
        raise ValueError(
            "calibration preflight coordinator is inaccessible"
        ) from error
    context = _CalibrationCoordinatorContext(
        coordinator, _COORDINATOR_CONTEXT_KEY,
    )
    try:
        yield context
    finally:
        context._active = False
        try:
            lock.__exit__(None, None, None)
        except (OSError, TrainingStoreError) as error:
            raise ValueError(
                "calibration preflight coordinator is inaccessible"
            ) from error


def _reject_incomplete_preflight_transaction(root_handle: RootHandle) -> None:
    try:
        data = _read_optional_anchored_bytes(
            root_handle,
            _PREFLIGHT_TRANSACTION,
            maximum=MAX_CALIBRATION_TRANSACTION_BYTES,
        )
    except (OSError, TrainingStoreError, ValueError) as error:
        raise ValueError("incomplete calibration preflight transaction is invalid") from error
    if data is not None:
        raise ValueError("incomplete legacy calibration preflight transaction exists")


def _legacy_transaction_value(
    value: Any,
    data: bytes,
    *,
    root_handle: RootHandle,
    report_target: _AnchoredReportTarget,
    include_root_path: bool,
    legacy_kind: str,
) -> dict[str, Any]:
    fields = {
        "schema_version", "generation_id", "manifest_hash",
        "generation_root_device", "generation_root_inode",
        "report_parent", "report_parent_device", "report_parent_inode",
        "report_name", "previous_report", "previous_pointer",
        "new_report_hash", "new_pointer_hash",
    }
    if include_root_path:
        fields.add("generation_root")
    if (
        type(value) is not dict
        or set(value) != fields
        or data != _canonical_bytes(value) + b"\n"
        or value["schema_version"] != _PREFLIGHT_TRANSACTION_SCHEMA
        or type(value["generation_id"]) is not str
        or not _GENERATION_ID.fullmatch(value["generation_id"])
        or type(value["manifest_hash"]) is not str
        or not _SHA256.fullmatch(value["manifest_hash"])
        or type(value["generation_root_device"]) is not int
        or type(value["generation_root_inode"]) is not int
        or type(value["report_parent"]) is not str
        or not os.path.isabs(value["report_parent"])
        or type(value["report_parent_device"]) is not int
        or type(value["report_parent_inode"]) is not int
        or type(value["report_name"]) is not str
        or not value["report_name"]
        or value["report_name"] in {".", ".."}
        or os.sep in value["report_name"]
        or type(value["new_report_hash"]) is not str
        or not _SHA256.fullmatch(value["new_report_hash"])
        or type(value["new_pointer_hash"]) is not str
        or not _SHA256.fullmatch(value["new_pointer_hash"])
        or (
            include_root_path
            and (
                type(value["generation_root"]) is not str
                or not os.path.isabs(value["generation_root"])
            )
        )
    ):
        raise ValueError("legacy_journal_requires_manual_recovery")
    previous_report = _decoded_previous(
        value["previous_report"], "previous report",
        maximum=MAX_CALIBRATION_REPORT_BYTES,
    )
    previous_pointer = _decoded_previous(
        value["previous_pointer"], "previous pointer",
        maximum=MAX_CALIBRATION_POINTER_BYTES,
    )
    if previous_pointer is not None:
        _parse_calibration_pointer_bytes(previous_pointer)
    root_path = value.get("generation_root", str(root_handle.path))
    converted = {
        "schema_version": _COORDINATOR_TRANSACTION_SCHEMA,
        "updates_pointer": True,
        "generation_id": value["generation_id"],
        "manifest_hash": value["manifest_hash"],
        "generation_root": root_path,
        "generation_root_normalized": _normalized_transaction_path(root_path),
        "generation_root_device": value["generation_root_device"],
        "generation_root_inode": value["generation_root_inode"],
        "report_parent": value["report_parent"],
        "report_name": value["report_name"],
        "report_target_normalized": _normalized_transaction_path(
            Path(value["report_parent"]) / value["report_name"]
        ),
        "report_parent_device": value["report_parent_device"],
        "report_parent_inode": value["report_parent_inode"],
        "previous_report": value["previous_report"],
        "previous_pointer": value["previous_pointer"],
        "new_report": None,
        "new_pointer": None,
        "new_report_hash": value["new_report_hash"],
        "new_pointer_hash": value["new_pointer_hash"],
        "legacy_kind": legacy_kind,
    }
    legacy_report_target = _AnchoredReportTarget(
        report_target.parent.path / value["report_name"],
        report_target.parent,
        value["report_name"],
    )
    _verify_transaction_authorities(
        converted, root_handle, legacy_report_target,
    )
    current_report = _read_optional_anchored_bytes(
        report_target.parent, legacy_report_target.name,
        maximum=MAX_CALIBRATION_REPORT_BYTES,
    )
    current_pointer = _read_optional_calibration_pointer(root_handle)
    converted["new_report"] = _encoded_expected(
        current_report, converted["new_report_hash"],
    )
    converted["new_pointer"] = _encoded_expected(
        current_pointer, converted["new_pointer_hash"],
    )
    return converted


def _legacy_report_target_matches(
    value: Any,
    report_target: _AnchoredReportTarget,
) -> bool:
    if type(value) is not dict:
        raise ValueError("legacy_journal_requires_manual_recovery")
    required = {
        "report_parent", "report_parent_device", "report_parent_inode",
        "report_name",
    }
    if not required.issubset(value):
        raise ValueError("legacy_journal_requires_manual_recovery")
    if (
        type(value["report_parent"]) is not str
        or not os.path.isabs(value["report_parent"])
        or type(value["report_name"]) is not str
        or not value["report_name"]
        or value["report_name"] in {".", ".."}
        or os.sep in value["report_name"]
    ):
        raise ValueError("legacy_journal_requires_manual_recovery")
    parent_info = os.fstat(report_target.parent.root_fd)
    if (
        value["report_parent_device"] != parent_info.st_dev
        or value["report_parent_inode"] != parent_info.st_ino
    ):
        return False
    stored_target = Path(value["report_parent"]) / value["report_name"]
    if (
        _normalized_transaction_path(stored_target)
        != _normalized_transaction_path(report_target.path)
    ):
        return False
    try:
        stored = os.stat(
            value["report_name"],
            dir_fd=report_target.parent.root_fd,
            follow_symlinks=False,
        )
        supplied = os.stat(
            report_target.name,
            dir_fd=report_target.parent.root_fd,
            follow_symlinks=False,
        )
    except FileNotFoundError:
        return True
    return (
        stat.S_ISREG(stored.st_mode)
        and stat.S_ISREG(supplied.st_mode)
        and (stored.st_dev, stored.st_ino) == (supplied.st_dev, supplied.st_ino)
    )


def _find_legacy_report_transaction(
    report_target: _AnchoredReportTarget,
) -> tuple[str, bytes, dict[str, Any]] | None:
    matches: list[tuple[str, bytes, dict[str, Any]]] = []
    candidates = 0
    entries = 0
    try:
        with os.scandir(report_target.parent.root_fd) as directory:
            for entry in directory:
                entries += 1
                if entries > MAX_LEGACY_REPORT_DIRECTORY_ENTRIES:
                    raise ValueError("legacy_journal_requires_manual_recovery")
                if not entry.name.startswith(_PREFLIGHT_JOURNAL_PREFIX):
                    continue
                candidates += 1
                if (
                    candidates > MAX_LEGACY_REPORT_JOURNALS
                    or not _LEGACY_REPORT_JOURNAL.fullmatch(entry.name)
                ):
                    raise ValueError("legacy_journal_requires_manual_recovery")
                data = _read_optional_anchored_bytes(
                    report_target.parent,
                    entry.name,
                    maximum=MAX_CALIBRATION_TRANSACTION_BYTES,
                )
                if data is None:
                    raise ValueError("legacy_journal_requires_manual_recovery")
                value = _json_from_descriptor(
                    data, "legacy calibration report transaction",
                )
                if _legacy_report_target_matches(value, report_target):
                    matches.append((entry.name, data, value))
    except (OSError, TrainingStoreError) as error:
        raise ValueError("legacy_journal_requires_manual_recovery") from error
    if len(matches) > 1:
        raise ValueError("legacy_journal_requires_manual_recovery")
    return None if not matches else matches[0]


def _read_legacy_preflight_transaction(
    root_handle: RootHandle,
    report_target: _AnchoredReportTarget,
) -> dict[str, Any] | None:
    try:
        root_data = _read_optional_anchored_bytes(
            root_handle, _PREFLIGHT_TRANSACTION,
            maximum=MAX_CALIBRATION_TRANSACTION_BYTES,
        )
        report_transaction = _find_legacy_report_transaction(report_target)
        report_name = (
            None if report_transaction is None else report_transaction[0]
        )
        report_data = (
            None if report_transaction is None else report_transaction[1]
        )
        report_value = (
            None if report_transaction is None else report_transaction[2]
        )
        if root_data is None and report_data is None:
            return None
        if root_data is None:
            return _legacy_transaction_value(
                report_value, report_data,
                root_handle=root_handle,
                report_target=report_target,
                include_root_path=True,
                legacy_kind="report-only-v1",
            )
        root_value = _json_from_descriptor(
            root_data, "legacy calibration root transaction",
        )
        if root_value.get("schema_version") == _PREFLIGHT_TRANSACTION_SCHEMA:
            if report_data is not None:
                raise ValueError("legacy_journal_requires_manual_recovery")
            return _legacy_transaction_value(
                root_value, root_data,
                root_handle=root_handle,
                report_target=report_target,
                include_root_path=False,
                legacy_kind="root-v1",
            )
        marker_fields = {
            "schema_version", "journal_name", "journal_hash", "generation_root",
            "generation_root_device", "generation_root_inode", "report_parent",
            "report_parent_device", "report_parent_inode", "report_name",
        }
        if (
            type(root_value) is not dict
            or set(root_value) != marker_fields
            or root_data != _canonical_bytes(root_value) + b"\n"
            or root_value["schema_version"] != _PREFLIGHT_MARKER_SCHEMA
            or report_data is None
            or root_value["journal_name"] != report_name
            or root_value["journal_hash"] != _sha256_bytes(report_data)
        ):
            raise ValueError("legacy_journal_requires_manual_recovery")
        converted = _legacy_transaction_value(
            report_value, report_data,
            root_handle=root_handle,
            report_target=report_target,
            include_root_path=True,
            legacy_kind="report-marker-v1",
        )
        for field in (
            "generation_root", "generation_root_device", "generation_root_inode",
            "report_parent", "report_parent_device", "report_parent_inode",
            "report_name",
        ):
            if root_value[field] != report_value[field]:
                raise ValueError("legacy_journal_requires_manual_recovery")
        return converted
    except (
        AttributeError, KeyError, OSError, TrainingStoreError,
        TypeError, UnicodeError, ValueError,
    ) as error:
        if str(error) == "legacy_journal_requires_manual_recovery":
            raise
        raise ValueError("legacy_journal_requires_manual_recovery") from error


def _recover_legacy_preflight_transaction_locked(
    coordinator: RootHandle,
    root_handle: RootHandle,
    report_target: _AnchoredReportTarget,
) -> None:
    transaction = _read_legacy_preflight_transaction(root_handle, report_target)
    if transaction is None:
        return
    _write_coordinator_transaction(coordinator, transaction)
    legacy_report_target = _AnchoredReportTarget(
        report_target.parent.path / transaction["report_name"],
        report_target.parent,
        transaction["report_name"],
    )
    _recover_preflight_transaction_opened(
        coordinator, root_handle, legacy_report_target,
    )


def _recover_legacy_report_transaction(
    coordinator: RootHandle,
    report_target: _AnchoredReportTarget,
) -> bool:
    report_transaction = _find_legacy_report_transaction(report_target)
    if report_transaction is None:
        return False
    value = report_transaction[2]
    recorded_root = value.get("generation_root")
    if type(recorded_root) is not str or not os.path.isabs(recorded_root):
        raise ValueError("legacy_journal_requires_manual_recovery")
    try:
        with _secure_publication_lock(
            Path(recorded_root), create=False,
        ) as root_handle:
            _recover_legacy_preflight_transaction_locked(
                coordinator, root_handle, report_target,
            )
    except TrainingStoreError as error:
        raise ValueError("legacy_journal_requires_manual_recovery") from error
    return True


def _new_coordinator_transaction(
    *,
    root_handle: RootHandle,
    report_target: _AnchoredReportTarget,
    previous_report: bytes | None,
    previous_pointer: bytes | None,
    report_bytes: bytes,
    pointer_bytes: bytes | None,
    publication: CalibrationPublication | None,
) -> dict[str, Any]:
    root_handle.verify()
    report_target.verify()
    root_info = os.fstat(root_handle.root_fd)
    report_info = os.fstat(report_target.parent.root_fd)
    return {
        "schema_version": _COORDINATOR_TRANSACTION_SCHEMA,
        "updates_pointer": publication is not None,
        "generation_id": None if publication is None else publication.generation_id,
        "manifest_hash": None if publication is None else publication.manifest_hash,
        "generation_root": str(root_handle.path),
        "generation_root_normalized": _normalized_transaction_path(root_handle.path),
        "generation_root_device": root_info.st_dev,
        "generation_root_inode": root_info.st_ino,
        "report_parent": str(report_target.parent.path),
        "report_name": report_target.name,
        "report_target_normalized": _normalized_transaction_path(report_target.path),
        "report_parent_device": report_info.st_dev,
        "report_parent_inode": report_info.st_ino,
        "previous_report": _encoded_previous(previous_report),
        "previous_pointer": _encoded_previous(previous_pointer),
        "new_report": _encoded_previous(report_bytes),
        "new_pointer": _encoded_previous(pointer_bytes),
        "new_report_hash": _sha256_bytes(report_bytes),
        "new_pointer_hash": _transaction_state_hash(pointer_bytes),
        "legacy_kind": None,
    }


def _publish_preflight_transaction_locked(
    *,
    coordinator_context: _CalibrationCoordinatorContext,
    root_handle: RootHandle,
    root: Path,
    report_target: _AnchoredReportTarget,
    report: Mapping[str, Any],
    publication: CalibrationPublication | None,
    first_five_park_anchors: Mapping[
        str, _VerifiedParkEvidenceAnchor
    ] | None = None,
    handoff_evidence_anchors: Mapping[
        tuple[str, str], _VerifiedHandoffEvidenceAnchor
    ] | None = None,
) -> CalibrationPublication | None:
    coordinator = _require_coordinator_context(coordinator_context)
    report_bytes = _canonical_bytes(dict(report)) + b"\n"
    if len(report_bytes) > MAX_CALIBRATION_REPORT_BYTES:
        raise ValueError("calibration preflight report exceeds size limit")
    previous_report = _read_optional_anchored_bytes(
        report_target.parent, report_target.name,
        maximum=MAX_CALIBRATION_REPORT_BYTES,
    )
    previous_pointer = _read_optional_calibration_pointer(root_handle)
    pointer_bytes = previous_pointer
    if publication is not None:
        if (
            report.get("output_generation_id") != publication.generation_id
            or report.get("output_manifest_hash") != publication.manifest_hash
        ):
            raise ValueError("preflight report does not bind the calibration publication")
        pointer_bytes = _canonical_bytes({
            "generation_id": publication.generation_id,
            "manifest_hash": publication.manifest_hash,
        }) + b"\n"
        _parse_calibration_pointer_bytes(pointer_bytes)
    transaction = _new_coordinator_transaction(
        root_handle=root_handle,
        report_target=report_target,
        previous_report=previous_report,
        previous_pointer=previous_pointer,
        report_bytes=report_bytes,
        pointer_bytes=pointer_bytes,
        publication=publication,
    )
    _write_coordinator_transaction(coordinator, transaction)
    try:
        _preflight_transaction_hook("after_global_journal", report)
        _preflight_transaction_hook("before_report", report)
        _replace_anchored_bytes(
            report_target.parent, report_target.name, report_bytes,
        )
        _preflight_transaction_hook("after_report", report)
        final = None
        if publication is not None:
            _replace_calibration_pointer(root_handle, pointer_bytes)
            with _OpenedCalibrationGeneration(
                root_handle, root, use_current=True,
            ) as opened:
                final = _validate_calibration_generation_opened(
                    opened,
                    first_five_park_anchors=first_five_park_anchors,
                    handoff_evidence_anchors=handoff_evidence_anchors,
                )
            if (
                final.generation_id != publication.generation_id
                or final.manifest_hash != publication.manifest_hash
            ):
                raise ValueError("preflight current publication binding failed")
        if (
            _read_optional_anchored_bytes(
                report_target.parent, report_target.name,
                maximum=MAX_CALIBRATION_REPORT_BYTES,
            ) != report_bytes
            or _read_optional_calibration_pointer(root_handle) != pointer_bytes
        ):
            raise ValueError("preflight report/current publication binding failed")
        _preflight_transaction_hook("after_pointer", report)
        root_handle.verify()
        report_target.verify()
        coordinator.verify()
        _preflight_transaction_hook("before_journal_cleanup", report)
        try:
            _remove_anchored_entry(coordinator, _COORDINATOR_TRANSACTION)
        except (OSError, TrainingStoreError) as error:
            raise ValueError(
                "calibration preflight coordinator is inaccessible"
            ) from error
    except Exception:
        try:
            _recover_preflight_transaction_opened(
                coordinator, root_handle, report_target,
            )
        except Exception as rollback_error:
            raise ValueError(
                "calibration preflight rollback failed; transaction remains incomplete"
            ) from rollback_error
        raise
    if final is None:
        return None
    return CalibrationPublication(
        final.generation_id, final.manifest_hash, final.manifest_path,
    )


def _publish_preflight_pair_locked(
    *,
    coordinator_context: _CalibrationCoordinatorContext,
    root_handle: RootHandle,
    root: Path,
    report_target: _AnchoredReportTarget,
    report: Mapping[str, Any],
    publication: CalibrationPublication,
    first_five_park_anchors: Mapping[str, _VerifiedParkEvidenceAnchor],
    handoff_evidence_anchors: Mapping[
        tuple[str, str], _VerifiedHandoffEvidenceAnchor
    ],
) -> CalibrationPublication:
    result = _publish_preflight_transaction_locked(
        coordinator_context=coordinator_context,
        root_handle=root_handle,
        root=root,
        report_target=report_target,
        report=report,
        publication=publication,
        first_five_park_anchors=first_five_park_anchors,
        handoff_evidence_anchors=handoff_evidence_anchors,
    )
    if result is None:
        raise ValueError("calibration preflight publication is unavailable")
    return result


def _publish_preflight_report_only(
    *,
    coordinator_context: _CalibrationCoordinatorContext,
    root_handle: RootHandle,
    root: Path,
    report_target: _AnchoredReportTarget,
    report: Mapping[str, Any],
) -> None:
    _publish_preflight_transaction_locked(
        coordinator_context=coordinator_context,
        root_handle=root_handle,
        root=root,
        report_target=report_target,
        report=report,
        publication=None,
    )


def _copy_file_to_descriptor(source: Path, descriptor: int) -> None:
    with source.open("rb") as handle:
        while block := handle.read(1024 * 1024):
            offset = 0
            while offset < len(block):
                written = os.write(descriptor, block[offset:])
                if written <= 0:
                    raise OSError("calibration generation short write")
                offset += written
    os.fsync(descriptor)


def _remove_calibration_stage(
    generations_fd: int,
    name: str,
    filenames: Iterable[str],
) -> None:
    try:
        stage_fd = _open_secure_directory_at(generations_fd, name)
    except FileNotFoundError:
        return
    try:
        for filename in filenames:
            try:
                os.unlink(filename, dir_fd=stage_fd)
            except FileNotFoundError:
                pass
    finally:
        os.close(stage_fd)
    os.rmdir(name, dir_fd=generations_fd)


def publish_calibration_generation(
    generation: CalibrationGeneration,
    output_root: str | os.PathLike[str],
    *,
    builder_revision: str,
    first_five_park_anchors: Mapping[str, _VerifiedParkEvidenceAnchor] | None,
    update_current: bool = False,
) -> CalibrationPublication:
    if update_current:
        raise TrainingStoreError(
            "calibration current may only be updated by calibration preflight"
        )
    root = _validate_output_root_separation(
        output_root,
        generation.source_training_root,
    )
    try:
        with _calibration_coordinator(recover=True) as coordinator_context:
            with _secure_publication_lock(root, create=True) as root_handle:
                return _publish_calibration_generation_locked(
                    generation,
                    root,
                    builder_revision=builder_revision,
                    first_five_park_anchors=first_five_park_anchors,
                    coordinator_context=coordinator_context,
                    root_handle=root_handle,
                )
    except TrainingStoreError as error:
        raise ValueError(str(error)) from error


def _publish_calibration_generation_locked(
    generation: CalibrationGeneration,
    output_root: str | os.PathLike[str],
    *,
    builder_revision: str,
    first_five_park_anchors: Mapping[
        str, _VerifiedParkEvidenceAnchor
    ] | None,
    coordinator_context: _CalibrationCoordinatorContext,
    root_handle: RootHandle,
) -> CalibrationPublication:
    coordinator = _require_coordinator_context(coordinator_context)
    coordinator.verify()
    if generation.logical_schema_version != CALIBRATION_LOGICAL_SCHEMA_VERSION:
        raise ValueError("calibration writers only emit the current logical schema")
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
    handoff_evidence_sources = {
        source
        for binding in generation.handoff_evidence_bindings
        for source in binding.source_sha256
    }
    first_five_evidence_sources = {
        source
        for binding in generation.first_five_evidence_bindings
        for source in binding.source_sha256
    }
    if not (
        base_sources
        | row_sources
        | handoff_evidence_sources
        | first_five_evidence_sources
    ).issubset(set(generation.verified_source_sha256)):
        raise ValueError("calibration generation includes unverified source records")

    root = _validate_output_root_separation(
        output_root,
        generation.source_training_root,
    )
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
        all_filenames = {
            *base_manifest["file_hashes"],
            *_CALIBRATION_FILES.values(),
            _BASE_MANIFEST_COPY,
            CALIBRATION_MANIFEST,
        }
        lock_context = nullcontext(root_handle)
        try:
            with lock_context as root_handle:
                _require_coordinator_context(coordinator_context)
                root_handle.verify()
                _reject_incomplete_preflight_transaction(root_handle)
                generations_fd = _open_secure_directory_at(
                    root_handle.root_fd, "generations", create=True,
                )
                stage_fd: int | None = None
                stage_name = f".generation-{os.getpid()}-{time.time_ns()}"
                try:
                    os.mkdir(stage_name, 0o700, dir_fd=generations_fd)
                    stage_fd = _open_secure_directory_at(generations_fd, stage_name)
                    file_hashes: dict[str, str] = {}
                    row_groups = dict(base_manifest["file_row_groups"])
                    for filename in sorted(base_manifest["file_hashes"]):
                        descriptor = _open_secure_regular_at(
                            stage_fd, filename, write=True, create_exclusive=True,
                        )
                        try:
                            _copy_file_to_descriptor(
                                base_generation / filename, descriptor,
                            )
                            file_hashes[filename] = _hash_open_descriptor(descriptor)
                            _verify_open_entry(stage_fd, filename, descriptor)
                        finally:
                            os.close(descriptor)
                    _write_regular_bytes(
                        stage_fd, _BASE_MANIFEST_COPY, base_manifest_bytes,
                    )
                    base_manifest_hash = (
                        "sha256:" + hashlib.sha256(base_manifest_bytes).hexdigest()
                    )
                    file_hashes[_BASE_MANIFEST_COPY] = base_manifest_hash
                    for family, filename in _CALIBRATION_FILES.items():
                        descriptor = _open_secure_regular_at(
                            stage_fd, filename, write=True, create_exclusive=True,
                        )
                        try:
                            row_groups[filename] = _write_calibration_table(
                                descriptor, grouped[family], schemas[family],
                            )
                            file_hashes[filename] = _hash_open_descriptor(descriptor)
                            _verify_open_entry(stage_fd, filename, descriptor)
                        finally:
                            os.close(descriptor)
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
                        "rebuilt_training_manifest_hash": base_manifest_hash,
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
                        "file_row_groups": dict(sorted(row_groups.items())),
                        "source_sha256": source_sha256,
                        "first_five_evidence_bindings": [
                            {
                                "game_id": binding.game_id,
                                "batting_team_id": binding.batting_team_id,
                                "park_id": binding.park_id,
                                "starter_entry_band": (
                                    binding.starter_entry_band
                                ),
                                "park_source_sha256": list(
                                    binding.park_source_sha256
                                ),
                                "starter_source_sha256": list(
                                    binding.starter_source_sha256
                                ),
                            }
                            for binding in generation.first_five_evidence_bindings
                        ],
                        "handoff_evidence_bindings": [
                            {
                                "game_id": binding.game_id,
                                "pitching_team_id": binding.pitching_team_id,
                                "starter_outs": binding.starter_outs,
                                "bridge_outs": binding.bridge_outs,
                                "official_bridge_runs": (
                                    binding.official_bridge_runs
                                ),
                                "source_sha256": list(binding.source_sha256),
                            }
                            for binding in generation.handoff_evidence_bindings
                        ],
                        "exclusions": coverage.exclusions,
                        "family_statuses": coverage.family_statuses,
                        "coverage_hash": canonical_json_hash(coverage.to_dict()),
                    }
                    manifest["generation_id"] = "g-" + canonical_json_hash(
                        _manifest_identity(manifest)
                    ).removeprefix("sha256:")
                    manifest_bytes = _canonical_bytes(manifest) + b"\n"
                    _write_regular_bytes(
                        stage_fd, CALIBRATION_MANIFEST, manifest_bytes,
                    )
                    os.fsync(stage_fd)
                    os.close(stage_fd)
                    stage_fd = None
                    generation_id = manifest["generation_id"]
                    _calibration_publication_hook(
                        "before_generation_commit", root_handle,
                    )
                    root_handle.verify()
                    try:
                        os.rename(
                            stage_name,
                            generation_id,
                            src_dir_fd=generations_fd,
                            dst_dir_fd=generations_fd,
                        )
                    except OSError as error:
                        if error.errno not in {errno.EEXIST, errno.ENOTEMPTY}:
                            raise
                        _remove_calibration_stage(
                            generations_fd, stage_name, all_filenames,
                        )
                    os.fsync(generations_fd)
                    with _OpenedCalibrationGeneration(
                        root_handle,
                        root,
                        generation_id=generation_id,
                    ) as opened:
                        validated = _validate_calibration_generation_opened(
                            opened,
                            first_five_park_anchors=first_five_park_anchors,
                            handoff_evidence_anchors={
                                (
                                    anchor.game_id,
                                    anchor.pitching_team_id,
                                ): anchor
                                for anchor in generation.verified_handoff_evidence_anchors
                            },
                        )
                    if validated.manifest != manifest:
                        raise FileExistsError(
                            "calibration generation ID contains different content"
                        )
                    root_handle.verify()
                finally:
                    if stage_fd is not None:
                        os.close(stage_fd)
                    try:
                        _remove_calibration_stage(
                            generations_fd, stage_name, all_filenames,
                        )
                    except (FileNotFoundError, OSError, TrainingStoreError):
                        pass
                    os.close(generations_fd)
                publication = CalibrationPublication(
                    validated.generation_id,
                    validated.manifest_hash,
                    validated.manifest_path,
                )
        except TrainingStoreError as error:
            raise ValueError(str(error)) from error
    return publication


@dataclass(frozen=True)
class ValidatedCalibrationGeneration:
    generation_id: str
    manifest_hash: str
    manifest_path: Path
    manifest: Mapping[str, Any]
    rows: tuple[CalibrationTrainingRow, ...]
    consumed_files: tuple[VerifiedFirstFiveTrustFile, ...]


def _read_rebuilt_base_generation(
    files: Mapping[str, int],
    base_manifest: Mapping[str, Any],
    base_manifest_bytes: bytes,
) -> TrainingDataset:
    generation_id = base_manifest.get("generation_id")
    if type(generation_id) is not str or not _GENERATION_ID.fullmatch(generation_id):
        raise ValueError("rebuilt base generation_id is invalid")
    base_files = {
        filename: files[filename]
        for filename in TRAINING_GENERATION_FILES
        if filename in files
    }
    try:
        return read_training_dataset_from_descriptors(
            generation_id=generation_id,
            manifest_hash="sha256:" + hashlib.sha256(
                base_manifest_bytes
            ).hexdigest(),
            manifest_bytes=base_manifest_bytes,
            files=base_files,
        )
    except TrainingDataError as error:
        raise ValueError(
            f"rebuilt base generation failed deep validation: {error}"
        ) from error


def _unique_calibration_rows(
    rows: Sequence[CalibrationTrainingRow],
    row_type: type[CalibrationTrainingRow],
    team_field: str,
    family: str,
) -> dict[tuple[str, str], CalibrationTrainingRow]:
    selected: dict[tuple[str, str], CalibrationTrainingRow] = {}
    for row in rows:
        if type(row) is not row_type:
            continue
        key = (row.game_id, getattr(row, team_field))
        if key in selected:
            raise ValueError(f"duplicate {family} calibration identity")
        selected[key] = row
    return selected


def _parse_handoff_evidence_bindings(
    value: Any,
) -> dict[tuple[str, str], _HandoffEvidenceBinding]:
    if type(value) is not list or len(value) > 4_000:
        raise ValueError("calibration handoff evidence bindings are invalid")
    bindings: dict[tuple[str, str], _HandoffEvidenceBinding] = {}
    canonical: list[dict[str, Any]] = []
    fields = {
        "game_id", "pitching_team_id", "starter_outs", "bridge_outs",
        "official_bridge_runs", "source_sha256",
    }
    for item in value:
        if (
            type(item) is not dict
            or set(item) != fields
            or type(item["source_sha256"]) is not list
        ):
            raise ValueError("calibration handoff evidence bindings are invalid")
        binding = _HandoffEvidenceBinding(
            item["game_id"],
            item["pitching_team_id"],
            item["starter_outs"],
            item["bridge_outs"],
            item["official_bridge_runs"],
            tuple(item["source_sha256"]),
        )
        key = (binding.game_id, binding.pitching_team_id)
        if key in bindings:
            raise ValueError("duplicate calibration handoff evidence binding")
        bindings[key] = binding
        canonical.append(item)
    if canonical != sorted(
        canonical,
        key=lambda item: (item["game_id"], item["pitching_team_id"]),
    ):
        raise ValueError("calibration handoff evidence bindings are not sorted")
    return bindings


def _parse_first_five_evidence_bindings(
    value: Any,
) -> dict[tuple[str, str], _FirstFiveEvidenceBinding]:
    if type(value) is not list or len(value) > 4_000:
        raise ValueError("calibration first-five evidence bindings are invalid")
    bindings: dict[tuple[str, str], _FirstFiveEvidenceBinding] = {}
    canonical: list[dict[str, Any]] = []
    fields = {
        "game_id", "batting_team_id", "park_id", "starter_entry_band",
        "park_source_sha256", "starter_source_sha256",
    }
    for item in value:
        if (
            type(item) is not dict
            or set(item) != fields
            or type(item["park_source_sha256"]) is not list
            or type(item["starter_source_sha256"]) is not list
        ):
            raise ValueError("calibration first-five evidence bindings are invalid")
        binding = _FirstFiveEvidenceBinding(
            item["game_id"],
            item["batting_team_id"],
            item["park_id"],
            item["starter_entry_band"],
            tuple(item["park_source_sha256"]),
            tuple(item["starter_source_sha256"]),
        )
        key = (binding.game_id, binding.batting_team_id)
        if key in bindings:
            raise ValueError("duplicate calibration first-five evidence binding")
        bindings[key] = binding
        canonical.append(item)
    if canonical != sorted(
        canonical,
        key=lambda item: (item["game_id"], item["batting_team_id"]),
    ):
        raise ValueError("calibration first-five evidence bindings are not sorted")
    return bindings


def _reconcile_calibration_rows(
    rows: Sequence[CalibrationTrainingRow],
    base_dataset: TrainingDataset,
    first_five_evidence_bindings: Mapping[
        tuple[str, str], _FirstFiveEvidenceBinding
    ],
    first_five_park_anchors: Mapping[str, _VerifiedParkEvidenceAnchor],
    handoff_evidence_bindings: Mapping[
        tuple[str, str], _HandoffEvidenceBinding
    ],
    handoff_evidence_anchors: Mapping[
        tuple[str, str], _VerifiedHandoffEvidenceAnchor
    ],
    conversion_row_type: type[
        ConversionSupportTrainingRowV1 | ConversionSupportTrainingRow
    ] = ConversionSupportTrainingRow,
) -> None:
    first_five = _unique_calibration_rows(
        rows, FirstFiveTrainingRow, "team_id", "first-five",
    )
    handoff = _unique_calibration_rows(
        rows, HandoffTrainingRow, "pitching_team_id", "handoff",
    )
    conversion = _unique_calibration_rows(
        rows, conversion_row_type, "batting_team_id", "conversion",
    )

    team_segments = {
        (row.game_id, row.team_id, row.segment_id): row
        for row in base_dataset.team_game_segments
    }
    starters = {
        (row.game_id, row.team_id): row
        for row in base_dataset.starter_appearances
    }
    expected_first_five: dict[
        tuple[str, str], tuple[TeamGameSegmentRow, TeamGameSegmentRow]
    ] = {}
    for game_id, team_id, segment_id in team_segments:
        if segment_id != "first_five":
            continue
        full = team_segments.get((game_id, team_id, "full_game"))
        if full is not None:
            expected_first_five[(game_id, team_id)] = (
                team_segments[(game_id, team_id, segment_id)], full,
            )
    if set(first_five) != set(expected_first_five):
        raise ValueError("first-five calibration cohort does not match base row pairs")
    if set(first_five_evidence_bindings) != set(first_five):
        raise ValueError(
            "first-five evidence bindings do not match calibration rows"
        )
    teams_by_game: dict[str, set[str]] = {}
    for game_id, team_id, segment_id in team_segments:
        if segment_id == "full_game":
            teams_by_game.setdefault(game_id, set()).add(team_id)
    for key, row in first_five.items():
        first, full = expected_first_five[key]
        binding = first_five_evidence_bindings[key]
        opponents = teams_by_game.get(row.game_id, set()) - {row.team_id}
        if len(opponents) != 1:
            raise ValueError("first-five base game does not have one opponent")
        opponent_id = next(iter(opponents))
        opposing_starter = starters.get((row.game_id, opponent_id))
        expected_starter_band = (
            None
            if opposing_starter is None
            else _starter_entry_band(opposing_starter.labels.outs)
        )
        expected_starter_sources = (
            () if opposing_starter is None else opposing_starter.source_hashes
        )
        if (
            binding.starter_entry_band != expected_starter_band
            or binding.starter_source_sha256 != expected_starter_sources
        ):
            raise ValueError(
                "first-five starter evidence disagrees with verified base starter"
            )
        anchor = first_five_park_anchors.get(row.game_id)
        if binding.park_id is not None and anchor is None:
            raise ValueError(
                "first-five park evidence requires an independent park anchor"
            )
        if anchor is not None and (
            binding.park_id != anchor.park_id
            or binding.park_source_sha256 != anchor.source_sha256
        ):
            raise ValueError(
                "first-five park evidence disagrees with verified source anchor"
            )
        expected = (
            first.game_date,
            first.scheduled_first_pitch,
            tuple(sorted(
                set(first.source_hashes)
                | set(full.source_hashes)
                | set(binding.source_sha256)
            )),
            min(first.feature_as_of, full.feature_as_of),
            max(first.label_available_at, full.label_available_at),
            first.labels.runs,
            full.labels.runs,
            binding.park_id,
            binding.starter_entry_band,
        )
        actual = (
            row.game_date,
            row.scheduled_first_pitch,
            row.source_sha256,
            row.feature_as_of,
            row.label_as_of,
            row.first_five_runs,
            row.full_game_runs,
            row.park_id,
            row.starter_entry_band,
        )
        if actual != expected:
            raise ValueError(
                "first-five calibration row disagrees with base or evidence rows"
            )
    if not set(first_five_park_anchors).issubset(teams_by_game):
        raise ValueError("verified first-five park anchor has no calibration game")

    bullpens = {
        (row.game_id, row.team_id): row
        for row in base_dataset.bullpen_segments
    }
    base_sources_by_game: dict[str, set[str]] = {}
    for base_row in base_dataset.all_rows:
        base_sources_by_game.setdefault(base_row.game_id, set()).update(
            base_row.source_hashes
        )
    expected_handoff = {
        key
        for key, starter in starters.items()
        if starter.labels.outs < 15 and key in bullpens
    }
    if set(handoff) != expected_handoff:
        raise ValueError("handoff calibration cohort does not match base rows")
    for key, row in handoff.items():
        starter = starters.get(key)
        bullpen = bullpens.get(key)
        if starter is None or bullpen is None:
            raise ValueError("handoff calibration row has unknown base game-team")
        base_lineage = set(starter.source_hashes) | set(bullpen.source_hashes)
        if (
            row.game_date != starter.game_date
            or row.scheduled_first_pitch != starter.scheduled_first_pitch
            or row.label_as_of != starter.label_available_at
        ):
            raise ValueError("handoff calibration identity disagrees with base starter")
        if row.starter_outs is not None and row.starter_outs != starter.labels.outs:
            raise ValueError("handoff starter_outs disagrees with base starter")
        if not base_lineage.issubset(row.source_sha256):
            raise ValueError("handoff calibration row is missing base source lineage")
        binding = handoff_evidence_bindings.get(key)
        binding_sources = set() if binding is None else set(binding.source_sha256)
        if binding is not None and (
            (
                row.starter_outs,
                row.bridge_outs,
                row.official_bridge_runs,
            )
            != (
                binding.starter_outs,
                binding.bridge_outs,
                binding.official_bridge_runs,
            )
            or not binding_sources.issubset(row.source_sha256)
        ):
            raise ValueError(
                "handoff row disagrees with same-game handoff evidence binding"
            )
        same_game_sources = base_sources_by_game.get(row.game_id, set())
        if set(row.source_sha256) - same_game_sources - binding_sources:
            raise ValueError(
                "handoff row includes source outside same-game handoff evidence"
            )
        anchor = handoff_evidence_anchors.get(key)
        if anchor is not None and (
            binding != anchor.claim
            or (
                row.starter_outs,
                row.bridge_outs,
                row.official_bridge_runs,
            )
            != (
                anchor.starter_outs,
                anchor.bridge_outs,
                anchor.official_bridge_runs,
            )
            or not set(anchor.relay_source_sha256).issubset(same_game_sources)
            or not set(anchor.all_source_sha256).issubset(row.source_sha256)
        ):
            raise ValueError(
                "handoff row disagrees with independent same-game handoff evidence"
            )
        if row.eligible and anchor is None:
            raise ValueError(
                "eligible handoff validation requires independent handoff evidence"
            )
    if not set(handoff_evidence_bindings).issubset(handoff):
        raise ValueError("handoff evidence binding has no calibration row")
    if not set(handoff_evidence_anchors).issubset(handoff):
        raise ValueError("verified handoff evidence anchor has no calibration row")

    full_games = {
        (row.game_id, row.team_id): row
        for row in base_dataset.team_game_segments
        if row.segment_id == "full_game"
    }
    if set(conversion) != set(full_games):
        raise ValueError("conversion calibration cohort does not match base rows")
    for key, row in conversion.items():
        full = full_games.get(key)
        if full is None:
            raise ValueError("conversion calibration row has unknown base game-team")
        if (
            row.game_date != full.game_date
            or row.scheduled_first_pitch != full.scheduled_first_pitch
            or row.label_as_of != full.label_available_at
            or not set(full.source_hashes).issubset(row.source_sha256)
        ):
            raise ValueError("conversion calibration identity disagrees with base row")


def validate_calibration_generation(
    path: str | os.PathLike[str],
    *,
    first_five_park_anchors: Mapping[
        str, _VerifiedParkEvidenceAnchor
    ] | None = None,
    source_training_pointer: VerifiedTrainingPointer | None = None,
    handoff_evidence_anchors: Mapping[
        tuple[str, str], _VerifiedHandoffEvidenceAnchor
    ] | None = None,
    current_pointer_bytes: bytes | None = None,
    manifest_snapshot_bytes: bytes | None = None,
) -> ValidatedCalibrationGeneration:
    requested = Path(path)
    if requested.name == CALIBRATION_CURRENT:
        if manifest_snapshot_bytes is not None:
            raise ValueError(
                "calibration manifest snapshot requires a manifest path"
            )
        root = requested.parent
        use_current = True
        generation_id = None
    else:
        if current_pointer_bytes is not None:
            raise ValueError(
                "calibration current pointer snapshot requires a current path"
            )
        if (
            requested.name != CALIBRATION_MANIFEST
            or requested.parent.parent.name != "generations"
        ):
            raise ValueError("calibration manifest path is outside generation layout")
        root = requested.parent.parent.parent
        use_current = False
        generation_id = requested.parent.name
    try:
        with _calibration_coordinator(recover=False):
            with _secure_publication_read_lock(root) as root_handle:
                _reject_incomplete_preflight_transaction(root_handle)
                with _OpenedCalibrationGeneration(
                    root_handle,
                    root,
                    generation_id=generation_id,
                    use_current=use_current,
                    current_pointer_bytes=current_pointer_bytes,
                    manifest_snapshot_bytes=manifest_snapshot_bytes,
                ) as opened:
                    return _validate_calibration_generation_opened(
                        opened,
                        first_five_park_anchors=first_five_park_anchors,
                        source_training_pointer=source_training_pointer,
                        handoff_evidence_anchors=handoff_evidence_anchors,
                    )
    except TrainingStoreError as error:
        raise ValueError(str(error)) from error


def _validate_calibration_generation_opened(
    opened: _OpenedCalibrationGeneration,
    *,
    first_five_park_anchors: Mapping[
        str, _VerifiedParkEvidenceAnchor
    ] | None = None,
    source_training_pointer: VerifiedTrainingPointer | None = None,
    handoff_evidence_anchors: Mapping[
        tuple[str, str], _VerifiedHandoffEvidenceAnchor
    ] | None = None,
) -> ValidatedCalibrationGeneration:
    generation_id = opened.generation_id
    manifest_path = opened.manifest_path
    manifest = opened.manifest
    manifest_bytes = opened.manifest_bytes
    manifest_hash = opened.manifest_hash
    logical_schema_version = opened.logical_schema_version
    calibration_files = opened.calibration_files
    logical_schema_hash = (
        LEGACY_CALIBRATION_LOGICAL_SCHEMA_HASH
        if logical_schema_version == LEGACY_CALIBRATION_LOGICAL_SCHEMA_VERSION
        else CALIBRATION_LOGICAL_SCHEMA_HASH
    )
    conversion_row_type = (
        ConversionSupportTrainingRowV1
        if logical_schema_version == LEGACY_CALIBRATION_LOGICAL_SCHEMA_VERSION
        else ConversionSupportTrainingRow
    )
    if set(manifest) != _CALIBRATION_MANIFEST_FIELDS:
        raise ValueError("calibration manifest fields are invalid")
    if source_training_pointer is not None and (
        type(source_training_pointer) is not VerifiedTrainingPointer
        or manifest.get("source_generation_id")
        != source_training_pointer.generation_id
        or manifest.get("source_manifest_hash")
        != source_training_pointer.manifest_hash
        or manifest.get("source_logical_schema_hash")
        != source_training_pointer.manifest.get("logical_schema_hash")
    ):
        raise ValueError(
            "calibration generation disagrees with independent source training pointer"
        )
    if manifest_bytes != _canonical_bytes(manifest) + b"\n":
        raise ValueError("calibration manifest must use canonical JSON")
    if (
        manifest["schema_version"] != CALIBRATION_GENERATION_SCHEMA
        or manifest["logical_schema_version"] != logical_schema_version
        or manifest["logical_schema_hash"] != logical_schema_hash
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
        or not {*calibration_files.values(), _BASE_MANIFEST_COPY}.issubset(file_hashes)
    ):
        raise ValueError("calibration file_hashes are invalid")
    for filename, digest in file_hashes.items():
        if (
            Path(filename).name != filename
            or type(digest) is not str
            or not _SHA256.fullmatch(digest)
            or filename not in opened.files
        ):
            raise ValueError(f"calibration file hash mismatch: {filename}")
    base_bytes = _read_open_descriptor(
        opened.files[_BASE_MANIFEST_COPY], MAX_JSON_BYTES,
    )
    base_manifest = _json_from_descriptor(base_bytes, "base training manifest")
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
        *calibration_files.values(),
        _BASE_MANIFEST_COPY,
    }
    if set(file_hashes) != expected_files:
        raise ValueError("calibration file_hashes are invalid")
    for filename, digest in base_manifest.get("file_hashes", {}).items():
        if file_hashes.get(filename) != digest:
            raise ValueError("rebuilt base file hashes do not match calibration generation")
    expected_row_groups = {
        **base_manifest.get("file_row_groups", {}),
        **{
            filename: manifest.get("file_row_groups", {}).get(filename)
            for filename in calibration_files.values()
        },
    }
    if (
        type(manifest["file_row_groups"]) is not dict
        or manifest["file_row_groups"] != dict(sorted(expected_row_groups.items()))
        or any(
            type(value) is not int or value < 1
            for value in manifest["file_row_groups"].values()
        )
    ):
        raise ValueError("calibration file_row_groups are invalid")
    schemas = _calibration_arrow_schemas(logical_schema_version)
    expected_schema_hashes = {
        **base_manifest["file_schema_hashes"],
        **{
            calibration_files[name]: _schema_hash(schemas[name])
            for name in calibration_files
        },
    }
    if manifest["table_schema_hashes"] != dict(sorted(expected_schema_hashes.items())):
        raise ValueError("calibration table schema hashes are invalid")
    expected_row_counts = {
        **base_manifest["row_counts"],
        **base_manifest["ledger_counts"],
        **{
            family: manifest["row_counts"].get(family)
            for family in calibration_files
        },
    }
    if (
        type(manifest["row_counts"]) is not dict
        or manifest["row_counts"] != dict(sorted(expected_row_counts.items()))
        or any(type(value) is not int or value < 0 for value in manifest["row_counts"].values())
    ):
        raise ValueError("calibration row_counts are invalid")
    rows: list[CalibrationTrainingRow] = []
    for family, filename in calibration_files.items():
        if manifest["table_schema_hashes"].get(filename) != _schema_hash(schemas[family]):
            raise ValueError("calibration table schema hash mismatch")
        try:
            values = read_parquet_descriptor(
                opened.files[filename],
                schemas[family],
                manifest["row_counts"].get(family),
                manifest["file_row_groups"][filename],
            )
        except TrainingDataError as error:
            raise ValueError(
                f"calibration table failed bounded deep validation: {error}"
            ) from error
        family_rows = tuple(calibration_row_from_dict(value) for value in values)
        if any(not _in_calibration_partition(row.game_date) for row in family_rows):
            raise ValueError("calibration row falls outside calibration date boundaries")
        rows.extend(family_rows)
    base_dataset = _read_rebuilt_base_generation(
        opened.files, base_manifest, base_bytes,
    )
    base_dates = [row.game_date for row in base_dataset.all_rows]
    if any(not _in_calibration_partition(game_date) for game_date in base_dates):
        raise ValueError("rebuilt base row falls outside calibration date boundaries")
    if not base_dates:
        raise ValueError("rebuilt base training tables contain no dated rows")
    declared_min = _parse_date(base_manifest.get("min_game_date"), "base min_game_date")
    declared_max = _parse_date(base_manifest.get("max_game_date"), "base max_game_date")
    if (min(base_dates), max(base_dates)) != (declared_min, declared_max):
        raise ValueError("rebuilt base declared date range does not match its rows")
    if any(not declared_min <= row.game_date <= declared_max for row in rows):
        raise ValueError("calibration row falls outside rebuilt base declared date range")
    first_five_evidence_bindings = _parse_first_five_evidence_bindings(
        manifest["first_five_evidence_bindings"]
    )
    if first_five_park_anchors is None:
        park_anchors: Mapping[str, _VerifiedParkEvidenceAnchor] = {}
    elif not isinstance(first_five_park_anchors, Mapping):
        raise ValueError("verified first-five park evidence anchors are invalid")
    else:
        park_anchors = dict(first_five_park_anchors)
    if any(
        type(key) is not str
        or type(value) is not _VerifiedParkEvidenceAnchor
        or key != value.game_id
        for key, value in park_anchors.items()
    ):
        raise ValueError("verified first-five park evidence anchors are invalid")
    handoff_evidence_bindings = _parse_handoff_evidence_bindings(
        manifest["handoff_evidence_bindings"]
    )
    if handoff_evidence_anchors is None:
        anchors: Mapping[
            tuple[str, str], _VerifiedHandoffEvidenceAnchor
        ] = {}
    elif not isinstance(handoff_evidence_anchors, Mapping):
        raise ValueError("verified handoff evidence anchors are invalid")
    else:
        anchors = dict(handoff_evidence_anchors)
    if any(
        type(key) is not tuple
        or len(key) != 2
        or type(value) is not _VerifiedHandoffEvidenceAnchor
        or key != (value.game_id, value.pitching_team_id)
        for key, value in anchors.items()
    ):
        raise ValueError("verified handoff evidence anchors are invalid")
    _reconcile_calibration_rows(
        rows,
        base_dataset,
        first_five_evidence_bindings,
        park_anchors,
        handoff_evidence_bindings,
        anchors,
        conversion_row_type,
    )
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
        tuple(row for row in rows if type(row) is conversion_row_type),
        logical_schema_version=logical_schema_version,
    )
    coverage = inspect_calibration_coverage(coverage_generation)
    if (
        manifest["exclusions"] != coverage.exclusions
        or manifest["family_statuses"] != coverage.family_statuses
        or manifest["coverage_hash"] != canonical_json_hash(coverage.to_dict())
    ):
        raise ValueError("calibration coverage manifest does not match table rows")
    _calibration_reader_hook(opened)
    opened.verify()
    return ValidatedCalibrationGeneration(
        generation_id,
        manifest_hash,
        manifest_path,
        MappingProxyType(dict(manifest)),
        tuple(sorted(rows, key=_row_sort_key)),
        opened.consumed_files(),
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


def _family_required_source_hashes(
    dataset: TrainingDataset,
) -> dict[str, tuple[str, ...]]:
    first_five_rows = tuple(
        row
        for row in dataset.team_game_segments
        if row.segment_id in {"first_five", "full_game"}
    )
    early_sides = {
        (row.game_id, row.team_id)
        for row in dataset.starter_appearances
        if row.labels.outs < 15
    }
    handoff_rows = tuple(
        row
        for row in dataset.all_rows
        if (
            type(row) is StarterAppearanceRow
            and (row.game_id, row.team_id) in early_sides
        )
        or (
            type(row) is BullpenSegmentRow
            and (row.game_id, row.team_id) in early_sides
        )
    )
    conversion_rows = tuple(
        row
        for row in dataset.team_game_segments
        if type(row) is TeamGameSegmentRow and row.segment_id == "full_game"
    )
    return {
        "first_five": _rebuilt_source_hashes(dataset.with_rows(first_five_rows)),
        "handoff": _rebuilt_source_hashes(dataset.with_rows(handoff_rows)),
        "run_conversion": _rebuilt_source_hashes(
            dataset.with_rows(conversion_rows)
        ),
    }


@dataclass(frozen=True)
class _HandoffEvidence:
    labels: Mapping[str, tuple[NormalizedHandoffLabel, ...]]
    exclusion_reasons: Mapping[tuple[str, str], tuple[str, ...]]
    anchors: Mapping[tuple[str, str], _VerifiedHandoffEvidenceAnchor]
    source_sha256: tuple[str, ...]


class _HandoffEvidenceError(ValueError):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _artifact_store_root(postgame_root: Path, game_date: date) -> Path:
    path = Path(os.path.abspath(os.fspath(postgame_root)))
    if path.name == game_date.isoformat() and path.parent.name == "postgame":
        return path.parent.parent
    if path.name == "postgame":
        return path.parent
    return path


def _read_official_handoff_result(
    official_postgame_root: Path,
    game: NormalizedHistoricalGame,
):
    try:
        artifact, record = read_latest_artifact(
            _artifact_store_root(official_postgame_root, game.game_date),
            "postgame",
            game.game_id,
            game_date=game.game_date,
        )
    except FileNotFoundError as error:
        raise _HandoffEvidenceError("official_postgame_missing") from error
    except ArtifactRevisionMismatchError as error:
        raise _HandoffEvidenceError("official_postgame_revision_mismatch") from error
    except ArtifactSelectionCorruptionError as error:
        raise _HandoffEvidenceError("official_postgame_selection_corrupt") from error
    except ArtifactCorruptionError as error:
        raise _HandoffEvidenceError("official_postgame_manifest_invalid") from error
    except (UnsafeArtifactPathError, ArtifactConflictError) as error:
        raise _HandoffEvidenceError("official_postgame_immutable_read_failed") from error
    if not isinstance(artifact, PostgameArtifact):
        raise _HandoffEvidenceError("official_postgame_invalid")
    if (
        artifact.game_id != game.game_id
        or artifact.away_team.team_id != game.away_team_id
        or artifact.home_team.team_id != game.home_team_id
    ):
        raise _HandoffEvidenceError("official_postgame_identity_mismatch")
    if getattr(artifact.official_status, "value", artifact.official_status) != "FINAL":
        raise _HandoffEvidenceError("official_postgame_not_final")
    if artifact.first_five_score is None or artifact.final_score is None:
        raise _HandoffEvidenceError("official_postgame_scores_missing")
    segment_runs = {
        (segment.team_id, segment.segment_id): segment.runs
        for segment in game.team_segments
    }
    expected_scores = {
        "first_five": (
            segment_runs.get((game.away_team_id, "first_five")),
            segment_runs.get((game.home_team_id, "first_five")),
        ),
        "full_game": (
            segment_runs.get((game.away_team_id, "full_game")),
            segment_runs.get((game.home_team_id, "full_game")),
        ),
    }
    actual_scores = {
        "first_five": (
            artifact.first_five_score.away,
            artifact.first_five_score.home,
        ),
        "full_game": (artifact.final_score.away, artifact.final_score.home),
    }
    if any(None in score for score in expected_scores.values()) or actual_scores != expected_scores:
        raise _HandoffEvidenceError("official_postgame_score_mismatch")
    official_starters = {line.team_id: line.outs for line in artifact.starter_lines}
    normalized_starters = {
        pitcher.team_id: pitcher.outs for pitcher in game.pitchers if pitcher.starter
    }
    if official_starters != normalized_starters:
        raise _HandoffEvidenceError("official_postgame_starter_mismatch")
    if not set(game.source_hashes).intersection(record.source_hashes):
        raise _HandoffEvidenceError("official_postgame_source_mismatch")
    return artifact, record


def _load_handoff_game(
    cache: SourceSnapshotCache,
    game: NormalizedHistoricalGame,
    official_postgame_root: Path,
) -> tuple[
    tuple[NormalizedHandoffLabel, ...],
    tuple[_VerifiedHandoffEvidenceAnchor, ...],
    tuple[str, ...],
]:
    record = cache.read("naver", game.game_date, game.game_id, "record")
    if not record.normalized or not isinstance(record.normalized[0], Mapping):
        raise _HandoffEvidenceError("malformed_handoff_record")
    normalized_record = record.normalized[0]
    batting_rows = normalized_record.get("team_batting", ())
    max_inning = max(
        (
            len(row.get("inning_runs", ()))
            for row in batting_rows
            if isinstance(row, Mapping)
        ),
        default=0,
    )
    relay_rows: list[tuple[Mapping[str, Any], str]] = []
    for inning in range(1, max_inning + 1):
        page = cache.read(
            "naver",
            game.game_date,
            game.game_id,
            f"relay-inning-{inning:02d}",
        )
        relay_rows.extend(
            (row, page.payload_hash)
            for row in page.normalized
            if isinstance(row, Mapping) and "game_id" in row
        )
    labels = _handoff_labels_from_cache(
        game.game_id,
        game.away_team_id,
        game.home_team_id,
        game.pitchers,
        _deduplicate_terminal_states(relay_rows),
    )
    _artifact, official = _read_official_handoff_result(
        official_postgame_root,
        game,
    )
    official_sources = set(official.source_hashes)
    if any(not set(label.source_sha256).issubset(official_sources) for label in labels):
        raise _HandoffEvidenceError("official_postgame_source_mismatch")
    authoritative_sources = tuple(sorted(official_sources | {official.revision}))
    anchors = tuple(
        _VerifiedHandoffEvidenceAnchor(
            game.game_id,
            label.team_id,
            label.starter_outs,
            label.bridge_outs,
            label.official_bridge_runs,
            label.source_sha256,
            authoritative_sources,
        )
        for label in labels
    )
    rebound = tuple(
        NormalizedHandoffLabel(
            anchor.pitching_team_id,
            anchor.starter_outs,
            anchor.bridge_outs,
            anchor.official_bridge_runs,
            anchor.source_sha256,
        )
        for anchor in anchors
    )
    return rebound, anchors, authoritative_sources


def _load_handoff_labels(
    source_cache: Path,
    games: Sequence[NormalizedHistoricalGame],
    official_postgame_root: Path,
) -> _HandoffEvidence:
    cache = SourceSnapshotCache(source_cache)
    result: dict[str, tuple[NormalizedHandoffLabel, ...]] = {}
    exclusions: dict[tuple[str, str], tuple[str, ...]] = {}
    anchors: dict[tuple[str, str], _VerifiedHandoffEvidenceAnchor] = {}
    sources: set[str] = set()
    for game in games:
        early_teams = tuple(sorted(
            pitcher.team_id
            for pitcher in game.pitchers
            if pitcher.starter and pitcher.outs < 15
        ))
        if not early_teams:
            continue
        try:
            labels, game_anchors, game_sources = _load_handoff_game(
                cache,
                game,
                official_postgame_root,
            )
            if {label.team_id for label in labels} != set(early_teams):
                raise _HandoffEvidenceError("missing_handoff_relay_interval")
            result[game.game_id] = labels
            anchors.update({
                (anchor.game_id, anchor.pitching_team_id): anchor
                for anchor in game_anchors
            })
            sources.update(game_sources)
        except _HandoffEvidenceError as error:
            for team_id in early_teams:
                exclusions[(game.game_id, team_id)] = (error.reason,)
        except (TrainingDataError, SourceCacheError, OSError, ValueError):
            for team_id in early_teams:
                exclusions[(game.game_id, team_id)] = ("malformed_handoff_evidence",)
    return _HandoffEvidence(
        MappingProxyType(dict(sorted(result.items()))),
        MappingProxyType(dict(sorted(exclusions.items()))),
        MappingProxyType(dict(sorted(anchors.items()))),
        tuple(sorted(sources)),
    )


@dataclass(frozen=True)
class _FrozenPublicationEvidence:
    bridge_expectations: Mapping[
        tuple[str, str], tuple[float, datetime, tuple[str, ...]]
    ]
    lineups: Mapping[
        tuple[str, str], tuple[tuple[str, ...], datetime, tuple[str, ...]]
    ]
    conversion_evidence: Mapping[tuple[str, str], HistoricalConversionEvidence]
    exclusion_reasons: Mapping[tuple[str, str], tuple[str, ...]]
    handoff_exclusion_reasons: Mapping[tuple[str, str], tuple[str, ...]]
    park_anchors: Mapping[str, _VerifiedParkEvidenceAnchor]
    source_sha256: tuple[str, ...]


@dataclass(frozen=True)
class VerifiedFirstFiveTrustFile:
    path: Path
    sha256: str
    size: int
    device: int
    inode: int


@dataclass(frozen=True)
class VerifiedFirstFiveTrustSnapshot:
    source_pointer: VerifiedTrainingPointer
    park_anchors: Mapping[str, _VerifiedParkEvidenceAnchor]
    source_sha256: tuple[str, ...]
    consumed_files: tuple[VerifiedFirstFiveTrustFile, ...]

    @property
    def input_paths(self) -> tuple[Path, ...]:
        return tuple(record.path for record in self.consumed_files)


_SNAPSHOT_FIELDS = {
    "schema_version", "game_date", "phase", "generated_at", "games",
    "source_provenance",
}
_SNAPSHOT_GAME_FIELDS = {
    "game_id", "game_date", "away_team_id", "home_team_id",
    "away_starter", "home_starter", "away_lineup", "home_lineup",
    "scheduled_first_pitch", "source_captured_at", "referenced_source_ids",
    "venue_id",
}
_LINEUP_FIELDS = {"team_id", "status", "final_lineup", "players"}
_LINEUP_PLAYER_FIELDS = {"team_id", "player_id", "name", "position", "slot"}
_EVIDENCE_BUNDLE_FIELDS = {"schema_version", "game_date", "games", "source_provenance"}
_EVIDENCE_GAME_FIELDS = {
    "schema_version", "game_id", "away_team_id", "home_team_id", "away", "home",
}
_BASEBALL_SIDE_FIELDS = {"batting_cycle", "bullpen", "hitters", "starter"}
_HITTERS_FIELDS = {"team_id", "players"}
_HITTER_REQUIRED_FIELDS = {
    "team_id", "player_id", "name", "slot", "expected_pa", "observed_pa",
    "source", "stabilization", "obp", "bb_rate", "contact_rate", "slg",
    "iso", "xbh_rate", "hr_rate", "speed", "gdp_rate", "cs_rate",
    "runner_out_rate",
}
_HITTER_OPTIONAL_FIELDS = {"lineup_slot", "missing_sample"}
_VISUAL_SIDE_FIELDS = {"team_id", "players"}
_VISUAL_REQUIRED_FIELDS = {
    "player_id", "source_player_code", "pitch_avg", "pitch_opportunities",
    "velocity_avg", "velocity_opportunities",
}
_SOURCE_PROVENANCE_FIELDS = {"selected_sources"}
_SOURCE_PROVENANCE_ROW_FIELDS = {
    "source_kind", "path", "observed_at", "statistics_through",
    "content_hash", "freshness_status",
}
_FINAL_SOURCE_KINDS = {"final", "confirmed_lineups", "final_lineups"}
_BASEBALL_CONVERSION_SOURCE_KINDS = {
    "baseball_evidence", "frozen_baseball_evidence", "historical_conversion",
    "statiz", "statiz_batters",
}
_VISUAL_SOURCE_KINDS = {"visual_response", "visual_batter", "visual_baseball"}


def _read_regular_bytes(path: Path, label: str) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"{label} must be a regular file")
    data = path.read_bytes()
    if len(data) > MAX_JSON_BYTES:
        raise ValueError(f"{label} exceeds size limit")
    return data


def _strict_object(
    value: Any,
    required: set[str],
    label: str,
    *,
    optional: set[str] | None = None,
) -> dict[str, Any]:
    if type(value) is not dict:
        raise ValueError(f"{label} must be an object")
    optional = optional or set()
    if not required.issubset(value) or not set(value).issubset(required | optional):
        raise ValueError(f"{label} fields are invalid")
    return value


def _strict_list(value: Any, label: str) -> list[Any]:
    if type(value) is not list or len(value) > 100:
        raise ValueError(f"{label} must be a bounded list")
    return value


def _game_map(value: Any, label: str) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for item in _strict_list(value, label):
        if type(item) is not dict:
            raise ValueError(f"{label} row must be an object")
        game_id = item.get("game_id")
        if type(game_id) is not str or game_id in result:
            raise ValueError(f"{label} game identity is invalid")
        result[game_id] = item
    return result


@dataclass(frozen=True)
class _ConversionSource:
    source_kind: str
    observed_at: datetime
    statistics_through: date | None
    content_hash: str


def _normalized_source_kind(value: Any, label: str) -> str:
    if type(value) is not str or not value or len(value) > 128:
        raise ValueError(f"{label} source_kind is invalid")
    normalized = value.casefold().replace("-", "_")
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,127}", normalized):
        raise ValueError(f"{label} source_kind is invalid")
    return normalized


def _conversion_sources(
    value: Any,
    *,
    label: str,
    first_pitch: datetime,
    allowed_kinds: set[str],
) -> tuple[_ConversionSource, ...]:
    provenance = _strict_object(value, _SOURCE_PROVENANCE_FIELDS, label)
    selected = _strict_list(provenance["selected_sources"], f"{label} selected_sources")
    if not selected:
        raise ValueError(f"{label} selected_sources must not be empty")
    result: list[_ConversionSource] = []
    identities: set[tuple[str, str, str]] = set()
    for item in selected:
        row = _strict_object(
            item, _SOURCE_PROVENANCE_ROW_FIELDS, f"{label} selected source",
        )
        source_kind = _normalized_source_kind(row["source_kind"], label)
        path = row["path"]
        if type(path) is not str or not path or len(path) > 4096:
            raise ValueError(f"{label} source path is invalid")
        observed_at = _parse_timestamp(row["observed_at"], f"{label} observed_at")
        if observed_at >= first_pitch:
            raise ValueError(f"{label} observed_at must precede first pitch")
        through_value = row["statistics_through"]
        statistics_through = (
            None
            if through_value is None
            else _parse_date(through_value, f"{label} statistics_through")
        )
        if statistics_through is not None and statistics_through >= first_pitch.date():
            raise ValueError(f"{label} statistics_through must precede game date")
        content_hash = row["content_hash"]
        if type(content_hash) is not str or not _SHA256.fullmatch(content_hash):
            raise ValueError(f"{label} content_hash is invalid")
        freshness = row["freshness_status"]
        if type(freshness) is not str or not freshness or len(freshness) > 128:
            raise ValueError(f"{label} freshness_status is invalid")
        identity = (source_kind, path, content_hash)
        if identity in identities:
            raise ValueError(f"{label} selected source is duplicated")
        identities.add(identity)
        if source_kind not in allowed_kinds:
            continue
        result.append(_ConversionSource(
            source_kind, observed_at, statistics_through, content_hash,
        ))
    if not result:
        raise ValueError(f"{label} lacks a selected source for its component")
    return tuple(result)


def _conversion_from_publication(
    *,
    game: NormalizedHistoricalGame,
    side: str,
    snapshot_game: Mapping[str, Any],
    baseball_game: Mapping[str, Any],
    visual_game: Mapping[str, Any],
    lineup_sources: Sequence[_ConversionSource],
    baseball_sources: Sequence[_ConversionSource],
    visual_sources: Sequence[_ConversionSource],
    publication_sha256: tuple[str, ...],
    compiled_conversion: tuple[
        Mapping[str, Any], datetime, tuple[str, ...]
    ] | None,
) -> tuple[
    tuple[tuple[str, ...], datetime, tuple[str, ...]],
    HistoricalConversionEvidence,
]:
    team_id = game.away_team_id if side == "away" else game.home_team_id
    lineup = _strict_object(
        snapshot_game[f"{side}_lineup"],
        _LINEUP_FIELDS,
        f"{side} final lineup",
    )
    if (
        lineup["team_id"] != team_id
        or lineup["status"] != "final"
        or lineup["final_lineup"] is not True
    ):
        raise ValueError(f"{side} lineup is not strict final evidence")
    lineup_rows = []
    for item in _strict_list(lineup["players"], f"{side} lineup players"):
        row = _strict_object(item, _LINEUP_PLAYER_FIELDS, f"{side} lineup player")
        if row["team_id"] != team_id or type(row["slot"]) is not int:
            raise ValueError(f"{side} lineup player identity is invalid")
        lineup_rows.append(row)
    if sorted(row["slot"] for row in lineup_rows) != list(range(1, 10)):
        raise ValueError(f"{side} lineup must contain slots one through nine")
    lineup_rows.sort(key=lambda row: row["slot"])
    lineup_ids = tuple(row["player_id"] for row in lineup_rows)
    if (
        len(set(lineup_ids)) != 9
        or any(type(value) is not str or not _SAFE_ID.fullmatch(value) for value in lineup_ids)
    ):
        raise ValueError(f"{side} lineup player IDs are invalid")

    baseball_side = _strict_object(
        baseball_game[side], _BASEBALL_SIDE_FIELDS, f"{side} baseball evidence",
    )
    hitters = _strict_object(
        baseball_side["hitters"],
        _HITTERS_FIELDS,
        f"{side} hitter evidence",
    )
    if hitters["team_id"] != team_id:
        raise ValueError(f"{side} hitter team identity mismatch")
    profiles: dict[str, dict[str, Any]] = {}
    for item in _strict_list(hitters["players"], f"{side} hitter profiles"):
        profile = _strict_object(
            item,
            _HITTER_REQUIRED_FIELDS,
            f"{side} hitter profile",
            optional=_HITTER_OPTIONAL_FIELDS,
        )
        player_id = profile["player_id"]
        if (
            profile["team_id"] != team_id
            or type(player_id) is not str
            or player_id in profiles
        ):
            raise ValueError(f"{side} hitter profile identity is invalid")
        expected_pa = profile["expected_pa"]
        observed_pa = profile["observed_pa"]
        if (
            type(expected_pa) not in (int, float)
            or not math.isfinite(float(expected_pa))
            or float(expected_pa) <= 0
            or type(observed_pa) is not int
            or observed_pa < 0
        ):
            raise ValueError(f"{side} hitter profile opportunities are invalid")
        profiles[player_id] = profile
    ordered_profiles = [profiles.get(player_id) for player_id in lineup_ids]
    complete_profiles = all(profile is not None for profile in ordered_profiles)
    profile_rows = [profile for profile in ordered_profiles if profile is not None]
    if complete_profiles and any(
        profile["slot"] != slot
        for slot, profile in enumerate(profile_rows, start=1)
    ):
        raise ValueError(f"{side} hitter profile order is invalid")

    visual_side = _strict_object(
        visual_game[side], _VISUAL_SIDE_FIELDS, f"{side} visual evidence",
    )
    if visual_side["team_id"] != team_id:
        raise ValueError(f"{side} visual team identity mismatch")
    visuals: dict[str, dict[str, Any]] = {}
    for item in _strict_list(visual_side["players"], f"{side} visual players"):
        visual = _strict_object(
            item,
            _VISUAL_REQUIRED_FIELDS,
            f"{side} visual player",
        )
        player_id = visual["player_id"]
        if type(player_id) is not str or player_id in visuals:
            raise ValueError(f"{side} visual player identity is invalid")
        for name in ("pitch_opportunities", "velocity_opportunities"):
            if type(visual[name]) is not int or visual[name] < 0:
                raise ValueError(f"{side} visual opportunities are invalid")
        visuals[player_id] = visual

    compiled_feature_as_of: datetime | None = None
    compiled_sources: tuple[str, ...] = ()
    if compiled_conversion is None:
        traffic_lift = traffic_opportunities = None
        damage_lift = damage_opportunities = None
        conversion_lift = conversion_opportunities = None
        top_six_xbh = top_six_xbh_opportunities = None
        top_six_xbh_prior = None
        connected_pairs = lineup_breaks = adjacency_opportunities = None
        adjacency_prior = None
        gdp_rate = gdp_opportunities = None
        gdp_prior = None
        runner_rate = runner_opportunities = None
        runner_prior = None
        visual_players = None
        lineup_size = 9
        effective_pa = None
    else:
        compiled_side, compiled_feature_as_of, compiled_sources = compiled_conversion
        components = compiled_side["components"]
        coverage = compiled_side["coverage"]
        traffic = components["traffic_lift"]
        damage = components["damage_lift"]
        conversion = components["conversion_lift"]
        top_six = components["top_six_extra_base_hit_density"]
        adjacency = components["top_six_adjacency"]
        gdp = components["ground_ball_double_play_exposure"]
        runner = components["runner_advancement"]
        traffic_lift = traffic["value"]
        traffic_opportunities = traffic["opportunities"]
        damage_lift = damage["value"]
        damage_opportunities = damage["opportunities"]
        conversion_lift = conversion["value"]
        conversion_opportunities = conversion["opportunities"]
        top_six_xbh = top_six["value"] if top_six["eligible"] else None
        top_six_xbh_opportunities = (
            top_six["opportunities"] if top_six["eligible"] else None
        )
        top_six_xbh_prior = (
            top_six["prior"] if top_six["eligible"] else None
        )
        connected_pairs = (
            adjacency["connected_pairs"] if adjacency["eligible"] else None
        )
        lineup_breaks = (
            adjacency["lineup_break_count"] if adjacency["eligible"] else None
        )
        adjacency_opportunities = (
            adjacency["opportunities"] if adjacency["eligible"] else None
        )
        adjacency_prior = (
            adjacency["prior"] if adjacency["eligible"] else None
        )
        gdp_rate = gdp["value"]
        gdp_opportunities = gdp["opportunities"]
        gdp_prior = gdp["prior"] if gdp["observed"] else None
        runner_rate = runner["value"]
        runner_opportunities = runner["opportunities"]
        runner_prior = runner["prior"] if runner["observed"] else None
        visual_players = coverage["visual_players"]
        lineup_size = coverage["lineup_size"]
        effective_pa = coverage["effective_plate_appearances"]

    contributing_sources = tuple({
        source
        for source in (
            *lineup_sources,
            *baseball_sources,
            *visual_sources,
        )
    })
    feature_times = [source.observed_at for source in contributing_sources]
    if compiled_feature_as_of is not None:
        feature_times.append(compiled_feature_as_of)
    feature_as_of = max(feature_times)
    source_sha256 = tuple(sorted({
        *publication_sha256,
        *compiled_sources,
        *(source.content_hash for source in contributing_sources),
    }))

    evidence = HistoricalConversionEvidence(
        schema_version="historical-conversion-evidence.v1",
        game_id=game.game_id,
        game_date=game.game_date,
        scheduled_first_pitch=game.scheduled_first_pitch,
        batting_team_id=team_id,
        lineup_player_ids=lineup_ids,
        source_sha256=source_sha256,
        feature_as_of=feature_as_of,
        top_six_extra_base_hit_density=top_six_xbh,
        top_six_extra_base_hit_opportunities=top_six_xbh_opportunities,
        top_six_connected_pairs=connected_pairs,
        top_six_lineup_break_count=lineup_breaks,
        top_six_adjacency_opportunities=adjacency_opportunities,
        ground_ball_double_play_rate=gdp_rate,
        ground_ball_double_play_opportunities=gdp_opportunities,
        runner_advancement_rate=runner_rate,
        runner_advancement_opportunities=runner_opportunities,
        visual_players=visual_players,
        lineup_size=lineup_size,
        effective_plate_appearances=effective_pa,
        traffic_lift=traffic_lift,
        traffic_lift_opportunities=traffic_opportunities,
        damage_lift=damage_lift,
        damage_lift_opportunities=damage_opportunities,
        conversion_lift=conversion_lift,
        conversion_lift_opportunities=conversion_opportunities,
        top_six_extra_base_hit_prior=top_six_xbh_prior,
        top_six_adjacency_prior=adjacency_prior,
        ground_ball_double_play_prior=gdp_prior,
        runner_advancement_prior=runner_prior,
    )
    return (lineup_ids, feature_as_of, source_sha256), evidence


def _bridge_expectations_from_publication(
    final: Path,
    games: Sequence[NormalizedHistoricalGame],
    publication_sha256: tuple[str, ...],
) -> tuple[
    dict[tuple[str, str], tuple[float, datetime, tuple[str, ...]]],
    dict[tuple[str, str], tuple[str, ...]],
    tuple[str, ...],
    dict[
        tuple[str, str],
        tuple[Mapping[str, Any], datetime, tuple[str, ...]],
    ],
]:
    bundle_root = final / "v2-input"
    manifest_path = bundle_root / "manifest.json"
    config_path = final / "sources" / "runtime" / "config-snapshot.yaml"
    fitted_path = final / "sources" / "runtime" / "fitted-artifact.json"
    keys = [
        (game.game_id, team_id)
        for game in games
        for team_id in (game.away_team_id, game.home_team_id)
    ]
    if any(not path.is_file() or path.is_symlink() for path in (
        manifest_path, config_path, fitted_path,
    )):
        return (
            {},
            {key: ("missing_base_bridge_expectation",) for key in keys},
            (),
            {},
        )
    try:
        build, _build_bytes = _read_json(
            final / "PUBLICATION-BUILD.json", "publication build",
        )
        inputs = _strict_object(
            build.get("inputs"),
            {
                "run_id", "game_date", "frozen_input_hash", "source_tree_hash",
                "v1_capture_hashes", "fitted_artifact_hash", "config_hash",
            },
            "publication build inputs",
        )
        config_bytes = _read_regular_bytes(config_path, "runtime config snapshot")
        fitted_bytes = _read_regular_bytes(fitted_path, "runtime fitted snapshot")
        if (
            _file_sha256(config_path) != inputs["config_hash"]
            or _file_sha256(fitted_path) != inputs["fitted_artifact_hash"]
        ):
            raise ValueError("runtime snapshots do not match publication binding")
        config = load_config_bytes(config_bytes, source=str(config_path))
        priors, fitted_payload = load_live_prior_snapshot(fitted_bytes, config)
        fitted_times = tuple(
            _parse_timestamp(
                fitted_payload.get(name), f"runtime fitted {name}",
            )
            for name in ("generated_at", "fitted_at", "training_ended_at")
        )
        earliest_pitch = min(game.scheduled_first_pitch for game in games)
        if any(value >= earliest_pitch for value in fitted_times):
            raise ValueError("runtime fitted snapshot postdates first pitch")
        bundle = load_live_source_manifest(manifest_path, bundle_root)
        snapshot = bundle.payload(bundle.manifest.final_snapshot_source_id)
        snapshot_games = {
            row.get("game_id"): row
            for row in _strict_list(snapshot.get("games"), "live final snapshot games")
            if type(row) is dict and type(row.get("game_id")) is str
        }
        if len(snapshot_games) != len(snapshot.get("games", ())):
            raise ValueError("live final snapshot game identities are invalid")
        component_references = tuple(
            reference
            for reference in bundle.references.values()
            if reference.kind in {
                "final_snapshot", "baseball_evidence", "visual_response",
            }
        )
        if not component_references:
            raise ValueError("bridge compilation source references are missing")
        bound_hashes = tuple(sorted({
            *publication_sha256,
            _file_sha256(manifest_path),
            _file_sha256(config_path),
            _file_sha256(fitted_path),
            *(reference.sha256 for reference in component_references),
        }))
    except (
        OSError, UnicodeError, ValueError, LiveInputError, LivePriorError,
        LiveSourceError,
    ):
        return (
            {},
            {
                key: ("invalid_bound_frozen_handoff_evidence",)
                for key in keys
            },
            (),
            {},
        )

    expectations: dict[
        tuple[str, str], tuple[float, datetime, tuple[str, ...]]
    ] = {}
    conversion_evidence: dict[
        tuple[str, str],
        tuple[Mapping[str, Any], datetime, tuple[str, ...]],
    ] = {}
    exclusions: dict[tuple[str, str], tuple[str, ...]] = {}
    for game in games:
        game_keys = (
            (game.game_id, game.away_team_id),
            (game.game_id, game.home_team_id),
        )
        raw_game = snapshot_games.get(game.game_id)
        if raw_game is None:
            for key in game_keys:
                exclusions[key] = ("missing_base_bridge_expectation",)
            continue
        try:
            snapshot_captured_at = _parse_timestamp(
                raw_game.get("source_captured_at"),
                "live source_captured_at",
            )
            if (
                raw_game.get("game_date") != game.game_date.isoformat()
                or raw_game.get("away_team_id") != game.away_team_id
                or raw_game.get("home_team_id") != game.home_team_id
                or str(bundle.manifest.game_date) != game.game_date.isoformat()
                or _parse_timestamp(
                    raw_game.get("scheduled_first_pitch"),
                    "live scheduled_first_pitch",
                ) != game.scheduled_first_pitch
                or snapshot_captured_at >= game.scheduled_first_pitch
            ):
                raise ValueError("bridge compilation game identity mismatch")
            compiled = compile_live_game(
                raw_game, bundle, priors, config, "prospective",
            )
            baseball_input = compiled.baseball_input
            if (
                baseball_input.get("away_team") != game.away_team_id
                or baseball_input.get("home_team") != game.home_team_id
            ):
                raise ValueError("compiled bridge team identity mismatch")
            captured_at = tuple((
                _kst(reference.captured_at, "bridge source captured_at")
                for reference in component_references
            )) + fitted_times + (snapshot_captured_at,)
            if any(value >= game.scheduled_first_pitch for value in captured_at):
                raise ValueError("bridge source must precede first pitch")
            feature_as_of = max(captured_at)
            from analysis_tools.model_v2.run_conversion_support import (
                normalize_run_conversion_gate,
            )

            conversion_gate = normalize_run_conversion_gate(
                compiled.priority_context["run_conversion_gate"]
            )
            if conversion_gate["schema_version"] != "run-conversion-gate.v2":
                raise ValueError("compiled conversion evidence is not v2")
            bullpen = baseball_input.get("bullpen")
            if not isinstance(bullpen, Mapping):
                raise ValueError("compiled bullpen input is invalid")
            for side, team_id in (
                ("away", game.away_team_id), ("home", game.home_team_id),
            ):
                conversion_evidence[(game.game_id, team_id)] = (
                    {
                        "components": conversion_gate[side]["components"],
                        "coverage": conversion_gate[side]["coverage"],
                    },
                    feature_as_of,
                    bound_hashes,
                )
                value = bullpen.get(side)
                bridge = value.get("bridge_runs") if isinstance(value, Mapping) else None
                if (
                    type(bridge) not in (int, float)
                    or not math.isfinite(float(bridge))
                    or float(bridge) < 0
                ):
                    exclusions[(game.game_id, team_id)] = (
                        "missing_base_bridge_expectation",
                    )
                    continue
                expectations[(game.game_id, team_id)] = (
                    float(bridge), feature_as_of, bound_hashes,
                )
        except (LiveInputError, LiveSourceError, OSError, TypeError, ValueError):
            for key in game_keys:
                exclusions[key] = ("invalid_bound_frozen_handoff_evidence",)
    return expectations, exclusions, bound_hashes, conversion_evidence


def _load_frozen_publication_evidence(
    frozen_root: Path,
    games: Sequence[NormalizedHistoricalGame],
    *,
    publication_binding_roots: Mapping[date, Path] | None = None,
) -> _FrozenPublicationEvidence:
    publication_binding_roots = publication_binding_roots or {}
    games_by_date: dict[date, list[NormalizedHistoricalGame]] = {}
    for game in games:
        games_by_date.setdefault(game.game_date, []).append(game)
    bridges: dict[
        tuple[str, str], tuple[float, datetime, tuple[str, ...]]
    ] = {}
    lineups: dict[
        tuple[str, str], tuple[tuple[str, ...], datetime, tuple[str, ...]]
    ] = {}
    conversions: dict[tuple[str, str], HistoricalConversionEvidence] = {}
    exclusions: dict[tuple[str, str], tuple[str, ...]] = {}
    handoff_exclusions: dict[tuple[str, str], tuple[str, ...]] = {}
    park_anchors: dict[str, _VerifiedParkEvidenceAnchor] = {}
    sources: set[str] = set()
    for game_date, date_games in sorted(games_by_date.items()):
        final = frozen_root / game_date.isoformat() / "final"
        keys = [
            (game.game_id, team_id)
            for game in date_games
            for team_id in (game.away_team_id, game.home_team_id)
        ]
        if final.is_symlink() or not final.is_dir():
            for key in keys:
                exclusions[key] = ("missing_bound_frozen_publication",)
                handoff_exclusions[key] = ("missing_bound_frozen_handoff_evidence",)
            continue
        try:
            marker, _marker_bytes = _read_json(final / "FINALIZED", "FINALIZED")
            if (
                not verify_checksums(final)
                or not verify_publication_binding(
                    final,
                    run_id=marker.get("run_id"),
                    game_date=game_date,
                    expected_staging_root=publication_binding_roots.get(
                        game_date, final,
                    ),
                )
            ):
                raise ValueError("frozen publication binding is invalid")
            bundle = final / "v2-input"
            exact_paths = {
                name: bundle / name
                for name in (
                    "final-snapshot.json",
                    "baseball-evidence.json",
                    "visual-response.json",
                )
            }
            loaded = {
                name: _read_json(path, f"frozen {name}")
                for name, path in exact_paths.items()
            }
            for name, (raw, raw_bytes) in loaded.items():
                if raw_bytes != _canonical_bytes(raw) + b"\n":
                    raise ValueError(f"frozen {name} must use canonical JSON")
            snapshot = _strict_object(
                loaded["final-snapshot.json"][0],
                _SNAPSHOT_FIELDS,
                "final snapshot",
            )
            baseball = _strict_object(
                loaded["baseball-evidence.json"][0],
                _EVIDENCE_BUNDLE_FIELDS,
                "baseball evidence bundle",
            )
            visual = _strict_object(
                loaded["visual-response.json"][0],
                _EVIDENCE_BUNDLE_FIELDS,
                "visual evidence bundle",
            )
            date_text = game_date.isoformat()
            if (
                snapshot["schema_version"] != "kbo-pregame-snapshot.v1"
                or snapshot["game_date"] != date_text
                or snapshot["phase"] != "FINAL"
                or baseball["schema_version"] != "baseball-evidence-bundle.v1"
                or baseball["game_date"] != date_text
                or visual["schema_version"] != "visual-response-bundle.v1"
                or visual["game_date"] != date_text
            ):
                raise ValueError("frozen publication bundle identity is invalid")
            snapshot_rows = _game_map(snapshot["games"], "final snapshot games")
            baseball_rows = _game_map(baseball["games"], "baseball evidence games")
            visual_rows = _game_map(visual["games"], "visual evidence games")
            publication_sources = tuple(sorted({
                _file_sha256(path)
                for path in (
                    *exact_paths.values(),
                    bundle / "SHA256SUMS",
                    final / "FINALIZED",
                    final / "PUBLICATION-BUILD.json",
                    final / "pipeline-run.json",
                    final / "SHA256SUMS",
                )
            }))
            (
                bridge_values,
                bridge_reasons,
                bridge_sources,
                compiled_conversion_values,
            ) = (
                _bridge_expectations_from_publication(
                    final, date_games, publication_sources,
                )
            )
            bridges.update(bridge_values)
            handoff_exclusions.update(bridge_reasons)
            sources.update(bridge_sources)
            generated_at = _parse_timestamp(snapshot["generated_at"], "generated_at")
            published_at = _parse_timestamp(marker.get("published_at"), "published_at")
            sources.update(publication_sources)
        except (KeyError, OSError, TypeError, UnicodeError, ValueError):
            for key in keys:
                exclusions[key] = ("invalid_bound_frozen_publication",)
                if key not in bridges and key not in handoff_exclusions:
                    handoff_exclusions[key] = (
                        "invalid_bound_frozen_handoff_evidence",
                    )
            continue

        for game in date_games:
            game_keys = (
                (game.game_id, game.away_team_id),
                (game.game_id, game.home_team_id),
            )
            try:
                snapshot_game = _strict_object(
                    snapshot_rows.get(game.game_id),
                    _SNAPSHOT_GAME_FIELDS,
                    "final snapshot game",
                )
                baseball_game = _strict_object(
                    baseball_rows.get(game.game_id),
                    _EVIDENCE_GAME_FIELDS,
                    "baseball evidence game",
                )
                visual_game = _strict_object(
                    visual_rows.get(game.game_id),
                    _EVIDENCE_GAME_FIELDS,
                    "visual evidence game",
                )
                expected_identity = (
                    game.game_id,
                    game.away_team_id,
                    game.home_team_id,
                )
                for row in (snapshot_game, baseball_game, visual_game):
                    if (
                        row.get("game_id"),
                        row.get("away_team_id"),
                        row.get("home_team_id"),
                    ) != expected_identity:
                        raise ValueError("frozen publication game identity mismatch")
                captured_at = _parse_timestamp(
                    snapshot_game["source_captured_at"], "source_captured_at",
                )
                scheduled = _parse_timestamp(
                    snapshot_game["scheduled_first_pitch"], "scheduled_first_pitch",
                )
                if (
                    snapshot_game["game_date"] != game.game_date.isoformat()
                    or scheduled != game.scheduled_first_pitch
                    or max(generated_at, captured_at, published_at) >= scheduled
                ):
                    raise ValueError("frozen publication timing identity mismatch")
                lineup_sources = _conversion_sources(
                    snapshot["source_provenance"],
                    label="final snapshot provenance",
                    first_pitch=scheduled,
                    allowed_kinds=_FINAL_SOURCE_KINDS,
                )
                baseball_sources = _conversion_sources(
                    baseball["source_provenance"],
                    label="baseball evidence provenance",
                    first_pitch=scheduled,
                    allowed_kinds=_BASEBALL_CONVERSION_SOURCE_KINDS,
                )
                visual_sources = _conversion_sources(
                    visual["source_provenance"],
                    label="visual evidence provenance",
                    first_pitch=scheduled,
                    allowed_kinds=_VISUAL_SOURCE_KINDS,
                )
                game_sources = (
                    *lineup_sources, *baseball_sources, *visual_sources,
                )
                sources.update(
                    source.content_hash
                    for source in game_sources
                )
                park_anchors[game.game_id] = _VerifiedParkEvidenceAnchor(
                    game.game_id,
                    snapshot_game["venue_id"],
                    tuple(sorted({
                        *publication_sources,
                        *(source.content_hash for source in lineup_sources),
                    })),
                )
            except (KeyError, OSError, TypeError, UnicodeError, ValueError):
                for key in game_keys:
                    exclusions[key] = ("invalid_bound_frozen_publication",)
                continue

            for side, team_id in (
                ("away", game.away_team_id),
                ("home", game.home_team_id),
            ):
                key = (game.game_id, team_id)
                try:
                    lineup_value, evidence = _conversion_from_publication(
                        game=game,
                        side=side,
                        snapshot_game=snapshot_game,
                        baseball_game=baseball_game,
                        visual_game=visual_game,
                        lineup_sources=lineup_sources,
                        baseball_sources=baseball_sources,
                        visual_sources=visual_sources,
                        publication_sha256=publication_sources,
                        compiled_conversion=compiled_conversion_values.get(key),
                    )
                    if evidence.batting_team_id != team_id:
                        raise ValueError("frozen conversion side identity mismatch")
                    lineups[key] = lineup_value
                    conversions[key] = evidence
                except (KeyError, OSError, TypeError, UnicodeError, ValueError):
                    lineups.pop(key, None)
                    conversions.pop(key, None)
                    exclusions[key] = ("invalid_bound_frozen_publication",)
    return _FrozenPublicationEvidence(
        MappingProxyType(dict(sorted(bridges.items()))),
        MappingProxyType(dict(sorted(lineups.items()))),
        MappingProxyType(dict(sorted(conversions.items()))),
        MappingProxyType(dict(sorted(exclusions.items()))),
        MappingProxyType(dict(sorted(handoff_exclusions.items()))),
        MappingProxyType(dict(sorted(park_anchors.items()))),
        tuple(sorted(sources)),
    )


_MAX_FIRST_FIVE_TRUST_FILES = 512
_MAX_FIRST_FIVE_TRUST_FILE_BYTES = 32 * 1024 * 1024
_MAX_FIRST_FIVE_TRUST_TOTAL_BYTES = 128 * 1024 * 1024
_FIRST_FIVE_TRUST_CHUNK_BYTES = 1024 * 1024
_PLAIN_SHA256 = re.compile(r"^[0-9a-f]{64}$")


def _first_five_trust_snapshot_hook(stage: str, snapshot_root: Path) -> None:
    """Deterministic test hook at the capture/parse boundary."""


def _open_first_five_snapshot_parent(
    snapshot_root: Path,
    destination: Path,
) -> tuple[RootHandle, list[int], int, str]:
    try:
        relative = destination.relative_to(snapshot_root)
    except ValueError as error:
        raise ValueError("first-five trust destination escapes snapshot") from error
    if not relative.name or any(part in {"", ".", ".."} for part in relative.parts):
        raise ValueError("first-five trust destination is invalid")
    root_handle = _open_secure_root_handle(snapshot_root)
    descriptors: list[int] = []
    parent_fd = root_handle.root_fd
    try:
        for component in relative.parent.parts:
            descriptor = _open_secure_directory_at(
                parent_fd, component, create=True,
            )
            os.fchmod(descriptor, 0o700)
            descriptors.append(descriptor)
            parent_fd = descriptor
        return root_handle, descriptors, parent_fd, relative.name
    except BaseException:
        for descriptor in reversed(descriptors):
            os.close(descriptor)
        root_handle.close()
        raise


def _capture_first_five_trust_file(
    source: Path,
    destination: Path,
    *,
    maximum: int,
    snapshot_root: Path,
) -> VerifiedFirstFiveTrustFile:
    parent: RootHandle | None = None
    descriptor: int | None = None
    snapshot_handle: RootHandle | None = None
    snapshot_directories: list[int] = []
    target_descriptor: int | None = None
    try:
        parent = _open_secure_root_handle(source.parent)
        descriptor = _open_secure_regular_at(parent.root_fd, source.name)
        opened = os.fstat(descriptor)
        if opened.st_size > maximum:
            raise ValueError("first-five trust input exceeds size limit")
        (
            snapshot_handle,
            snapshot_directories,
            destination_parent_fd,
            destination_name,
        ) = _open_first_five_snapshot_parent(snapshot_root, destination)
        target_descriptor = os.open(
            destination_name,
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0),
            0o600,
            dir_fd=destination_parent_fd,
        )
        os.fchmod(target_descriptor, 0o600)
        digest = hashlib.sha256()
        copied = 0
        while True:
            chunk = os.pread(
                descriptor, _FIRST_FIVE_TRUST_CHUNK_BYTES, copied,
            )
            if not chunk:
                break
            copied += len(chunk)
            if copied > maximum:
                raise ValueError("first-five trust input exceeds size limit")
            offset = 0
            while offset < len(chunk):
                written = os.write(target_descriptor, chunk[offset:])
                if written <= 0:
                    raise OSError("short write for first-five trust snapshot")
                offset += written
            digest.update(chunk)
        os.fsync(target_descriptor)
        _verify_open_entry(
            destination_parent_fd, destination_name, target_descriptor,
        )
        source_digest = "sha256:" + digest.hexdigest()
        if (
            copied != opened.st_size
            or _hash_open_descriptor(descriptor) != source_digest
        ):
            raise ValueError(
                "first-five trust input changed during immutable capture"
            )
        _verify_open_entry(parent.root_fd, source.name, descriptor)
        parent.verify()
        current = os.fstat(descriptor)
        if (
            current.st_size != copied
            or (current.st_dev, current.st_ino)
            != (opened.st_dev, opened.st_ino)
        ):
            raise ValueError(
                "first-five trust input changed during immutable capture"
            )
        return VerifiedFirstFiveTrustFile(
            path=source.absolute(),
            sha256=source_digest,
            size=copied,
            device=opened.st_dev,
            inode=opened.st_ino,
        )
    except TrainingStoreError as error:
        raise ValueError(str(error)) from error
    finally:
        if target_descriptor is not None:
            os.close(target_descriptor)
        for snapshot_directory in reversed(snapshot_directories):
            os.close(snapshot_directory)
        if snapshot_handle is not None:
            snapshot_handle.close()
        if descriptor is not None:
            os.close(descriptor)
        if parent is not None:
            parent.close()


def _parse_first_five_checksum_names(data: bytes) -> dict[str, str]:
    try:
        lines = data.decode("ascii").splitlines()
    except UnicodeDecodeError as error:
        raise ValueError("first-five trust checksum file is invalid") from error
    if not lines or len(lines) > _MAX_FIRST_FIVE_TRUST_FILES - 2:
        raise ValueError("first-five trust checksum file count is invalid")
    declared: dict[str, str] = {}
    for line in lines:
        try:
            digest, name = line.split("  ", 1)
        except ValueError as error:
            raise ValueError("first-five trust checksum file is invalid") from error
        relative = Path(name)
        if (
            not _PLAIN_SHA256.fullmatch(digest)
            or not name
            or name in declared
            or relative.is_absolute()
            or name != relative.as_posix()
            or any(part in {"", ".", ".."} for part in relative.parts)
            or name in {"FINALIZED", "SHA256SUMS"}
        ):
            raise ValueError("first-five trust checksum file is invalid")
        declared[name] = "sha256:" + digest
    return declared


def _capture_first_five_training_source(
    pointer_path: Path,
    snapshot_root: Path,
) -> tuple[VerifiedTrainingPointer, list[VerifiedFirstFiveTrustFile]]:
    if pointer_path.name != CALIBRATION_CURRENT:
        raise ValueError("training pointer must be the lowercase current JSON pointer")
    destination_root = snapshot_root / "source-training"
    pointer_destination = destination_root / CALIBRATION_CURRENT
    records = [
        _capture_first_five_trust_file(
            pointer_path,
            pointer_destination,
            maximum=MAX_CALIBRATION_POINTER_BYTES,
            snapshot_root=snapshot_root,
        )
    ]
    pointer = _parse_calibration_pointer_bytes(pointer_destination.read_bytes())
    generation_id = pointer["generation_id"]
    source_generation = pointer_path.parent / "generations" / generation_id
    destination_generation = destination_root / "generations" / generation_id
    manifest_source = source_generation / "training-manifest-v3.json"
    manifest_destination = destination_generation / "training-manifest-v3.json"
    manifest_record = _capture_first_five_trust_file(
        manifest_source,
        manifest_destination,
        maximum=MAX_JSON_BYTES,
        snapshot_root=snapshot_root,
    )
    records.append(manifest_record)
    if manifest_record.sha256 != pointer["manifest_hash"]:
        raise ValueError("first-five trust training manifest hash mismatch")
    manifest = _json_from_descriptor(
        manifest_destination.read_bytes(), "first-five trust training manifest",
    )
    file_hashes = manifest.get("file_hashes")
    if (
        type(file_hashes) is not dict
        or set(file_hashes) != set(TRAINING_GENERATION_FILES)
    ):
        raise ValueError("first-five trust training file set is invalid")
    for filename in sorted(file_hashes):
        record = _capture_first_five_trust_file(
            source_generation / filename,
            destination_generation / filename,
            maximum=MAX_PARQUET_FILE_BYTES,
            snapshot_root=snapshot_root,
        )
        if record.sha256 != file_hashes[filename]:
            raise ValueError(
                f"first-five trust training file hash mismatch: {filename}"
            )
        records.append(record)
    parsed = resolve_training_pointer(pointer_destination)
    return VerifiedTrainingPointer(
        pointer_path=records[0].path,
        generation_id=parsed.generation_id,
        manifest_hash=parsed.manifest_hash,
        generation_path=records[0].path.parent / "generations" / parsed.generation_id,
        manifest=parsed.manifest,
        source_dataset=parsed.source_dataset,
    ), records


def _capture_first_five_final(
    source_final: Path,
    destination_final: Path,
    *,
    snapshot_root: Path,
) -> list[VerifiedFirstFiveTrustFile]:
    if source_final.is_symlink() or not source_final.is_dir():
        return []
    records = [
        _capture_first_five_trust_file(
            source_final / "SHA256SUMS",
            destination_final / "SHA256SUMS",
            maximum=MAX_JSON_BYTES,
            snapshot_root=snapshot_root,
        ),
        _capture_first_five_trust_file(
            source_final / "FINALIZED",
            destination_final / "FINALIZED",
            maximum=MAX_JSON_BYTES,
            snapshot_root=snapshot_root,
        ),
    ]
    declared = _parse_first_five_checksum_names(
        (destination_final / "SHA256SUMS").read_bytes()
    )
    actual_files: set[str] = set()
    for path in source_final.rglob("*"):
        mode = os.lstat(path).st_mode
        if stat.S_ISLNK(mode) or not (
            stat.S_ISREG(mode) or stat.S_ISDIR(mode)
        ):
            raise ValueError("first-five trust publication tree is invalid")
        if stat.S_ISREG(mode):
            actual_files.add(path.relative_to(source_final).as_posix())
    if actual_files != {*declared, "FINALIZED", "SHA256SUMS"}:
        raise ValueError("first-five trust publication file set is not closed")
    for name, expected_digest in sorted(declared.items()):
        record = _capture_first_five_trust_file(
            source_final / name,
            destination_final / name,
            maximum=_MAX_FIRST_FIVE_TRUST_FILE_BYTES,
            snapshot_root=snapshot_root,
        )
        if record.sha256 != expected_digest:
            raise ValueError(f"first-five trust publication hash mismatch: {name}")
        records.append(record)
    if len(records) > _MAX_FIRST_FIVE_TRUST_FILES:
        raise ValueError("first-five trust publication file count is invalid")
    if sum(record.size for record in records) > _MAX_FIRST_FIVE_TRUST_TOTAL_BYTES:
        raise ValueError("first-five trust publication exceeds size limit")
    return records


def load_first_five_park_trust(
    source_training_pointer: str | os.PathLike[str],
    frozen_pregame_root: str | os.PathLike[str],
) -> VerifiedFirstFiveTrustSnapshot:
    """Capture and verify one closed, independent Task 2 trust snapshot."""
    frozen_root = Path(frozen_pregame_root)
    if frozen_root.is_symlink() or not frozen_root.is_dir():
        raise ValueError("frozen pregame root must be a non-symlink directory")

    with tempfile.TemporaryDirectory(prefix="first-five-trust-") as directory:
        snapshot_root = Path(directory)
        os.chmod(snapshot_root, 0o700)
        pointer, records = _capture_first_five_training_source(
            Path(source_training_pointer), snapshot_root,
        )
        rows_by_game: dict[str, list[Any]] = {}
        for row in pointer.source_dataset.all_rows:
            if _in_calibration_partition(row.game_date):
                rows_by_game.setdefault(row.game_id, []).append(row)

        games: list[NormalizedHistoricalGame] = []
        for game_id, rows in sorted(rows_by_game.items()):
            full_game_teams = {
                row.team_id
                for row in rows
                if type(row) is TeamGameSegmentRow and row.segment_id == "full_game"
            }
            parts = game_id.split("-")
            if len(parts) not in {3, 4} or set(parts[1:3]) != full_game_teams:
                raise ValueError(
                    "source training game identity cannot anchor frozen park evidence"
                )
            game_dates = {row.game_date for row in rows}
            first_pitches = {row.scheduled_first_pitch for row in rows}
            if (
                len(game_dates) != 1
                or len(first_pitches) != 1
                or next(iter(game_dates)).strftime("%Y%m%d") != parts[0]
            ):
                raise ValueError(
                    "source training game timing cannot anchor frozen park evidence"
                )
            games.append(NormalizedHistoricalGame(
                schema_version="task6-normalized-v2",
                game_id=game_id,
                source_game_id=game_id,
                game_date=next(iter(game_dates)),
                scheduled_first_pitch=next(iter(first_pitches)),
                label_available_at=max(row.label_available_at for row in rows),
                season_type="regular",
                completion_status="final",
                away_team_id=parts[1],
                home_team_id=parts[2],
                source_hashes=tuple(sorted({
                    source for row in rows for source in row.source_hashes
                })),
                team_segments=(),
                pitchers=(),
                bullpens=(),
                pitch_events=(),
            ))

        snapshot_frozen_root = snapshot_root / "pregame"
        binding_roots: dict[date, Path] = {}
        for game_date in sorted({game.game_date for game in games}):
            source_final = frozen_root / game_date.isoformat() / "final"
            destination_final = (
                snapshot_frozen_root / game_date.isoformat() / "final"
            )
            captured = _capture_first_five_final(
                source_final,
                destination_final,
                snapshot_root=snapshot_root,
            )
            if captured:
                binding_roots[game_date] = source_final
                records.extend(captured)
        if len({record.path for record in records}) != len(records):
            raise ValueError("first-five trust snapshot contains duplicate inputs")

        _first_five_trust_snapshot_hook("after-capture", snapshot_root)
        frozen = _load_frozen_publication_evidence(
            snapshot_frozen_root,
            tuple(games),
            publication_binding_roots=binding_roots,
        )
        consumed = tuple(sorted(records, key=lambda record: record.path))
        return VerifiedFirstFiveTrustSnapshot(
            source_pointer=pointer,
            park_anchors=MappingProxyType(dict(sorted(frozen.park_anchors.items()))),
            source_sha256=frozen.source_sha256,
            consumed_files=consumed,
        )


def _run_calibration_preflight(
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
    generation_root = _validate_output_root_separation(
        output_generation_root,
        pointer.pointer_path.parent.resolve(strict=True),
    )
    if not frozen_pregame_root.is_dir():
        raise ValueError("frozen pregame root must be a directory")
    if not official_postgame_root.is_dir():
        raise ValueError("official postgame root must be a directory")
    report_path = _validate_report_path_separation(
        output,
        pointer.pointer_path.parent.resolve(strict=True),
        output_generation_root,
    )
    try:
        with _calibration_coordinator(recover=True) as coordinator_context:
            report_target = _open_anchored_report_target(report_path)
            with report_target:
                _recover_legacy_report_transaction(
                    coordinator_context.coordinator, report_target,
                )
                with _secure_publication_lock(
                    generation_root, create=True,
                ) as root_handle:
                    _recover_legacy_preflight_transaction_locked(
                        coordinator_context.coordinator,
                        root_handle,
                        report_target,
                    )
                    return _run_calibration_preflight_anchored(
                        pointer=pointer,
                        source_cache=source_cache,
                        frozen_pregame_root=frozen_pregame_root,
                        official_postgame_root=official_postgame_root,
                        generation_root=generation_root,
                        coordinator_context=coordinator_context,
                        root_handle=root_handle,
                        report_target=report_target,
                        builder_revision=builder_revision,
                    )
    except TrainingStoreError as error:
        raise ValueError(str(error)) from error


def _run_calibration_preflight_anchored(
    *,
    pointer: VerifiedTrainingPointer,
    source_cache: Path,
    frozen_pregame_root: Path,
    official_postgame_root: Path,
    generation_root: Path,
    coordinator_context: _CalibrationCoordinatorContext,
    root_handle: RootHandle,
    report_target: _AnchoredReportTarget,
    builder_revision: str,
) -> dict[str, Any]:
    _require_coordinator_context(coordinator_context)
    indexed = _index_verified_source_cache(source_cache)
    source_dataset = pointer.source_dataset.with_rows(
        row
        for row in pointer.source_dataset.all_rows
        if _in_calibration_partition(row.game_date)
    )
    expected = _rebuilt_source_hashes(source_dataset)
    missing = tuple(sorted(set(expected) - set(indexed)))
    family_required = _family_required_source_hashes(source_dataset)
    family_missing = {
        family: sorted(set(required) & set(missing))
        for family, required in family_required.items()
    }
    report: dict[str, Any] = {
        "schema_version": CALIBRATION_PREFLIGHT_SCHEMA,
        "status": "deferred",
        "training_window": [value.isoformat() for value in INITIAL_TRAINING_WINDOW],
        "initial_validation_window": [value.isoformat() for value in INITIAL_VALIDATION_WINDOW],
        "source_generation_id": pointer.generation_id,
        "source_manifest_hash": pointer.manifest_hash,
        "source_logical_schema_hash": pointer.manifest["logical_schema_hash"],
        "missing_source_sha256": list(missing),
        "family_missing_source_sha256": family_missing,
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
        _publish_preflight_report_only(
            coordinator_context=coordinator_context,
            root_handle=root_handle,
            root=generation_root,
            report_target=report_target,
            report=report,
        )
        return report
    start = max(INITIAL_TRAINING_WINDOW[0], date.fromisoformat(pointer.manifest["min_game_date"]))
    end = min(INITIAL_VALIDATION_WINDOW[1], date.fromisoformat(pointer.manifest["max_game_date"]))
    if start > end:
        _publish_preflight_report_only(
            coordinator_context=coordinator_context,
            root_handle=root_handle,
            root=generation_root,
            report_target=report_target,
            report=report,
        )
        return report
    games = load_normalized_source_cache(
        source_cache,
        start=start,
        end=end,
        regular_season_only=True,
    )
    if not games:
        _publish_preflight_report_only(
            coordinator_context=coordinator_context,
            root_handle=root_handle,
            root=generation_root,
            report_target=report_target,
            report=report,
        )
        return report
    dataset = build_training_rows(games, regular_season_only=True)
    rebuilt_hashes = _rebuilt_source_hashes(dataset)
    if not set(rebuilt_hashes).issubset(set(expected)):
        raise ValueError("rebuilt rows do not match the verified v3 source-hash ledger")
    handoff = _load_handoff_labels(
        source_cache,
        games,
        official_postgame_root,
    )
    frozen = _load_frozen_publication_evidence(frozen_pregame_root, games)
    verified = tuple(
        sorted(
            set(expected)
            | set(handoff.source_sha256)
            | set(frozen.source_sha256)
        )
    )
    generation = build_calibration_generation(
        source_dataset=dataset,
        games=games,
        source_pointer=pointer,
        verified_source_sha256=verified,
        handoff_labels=handoff.labels,
        handoff_evidence_anchors=handoff.anchors,
        base_bridge_expectations=frozen.bridge_expectations,
        historical_lineups=frozen.lineups,
        historical_conversion_evidence=frozen.conversion_evidence,
        first_five_park_anchors=frozen.park_anchors,
        handoff_exclusion_reasons={
            **frozen.handoff_exclusion_reasons,
            **handoff.exclusion_reasons,
        },
        conversion_exclusion_reasons=frozen.exclusion_reasons,
    )
    coverage = inspect_calibration_coverage(generation)
    publication = _publish_calibration_generation_locked(
        generation,
        generation_root,
        builder_revision=builder_revision,
        first_five_park_anchors=frozen.park_anchors,
        coordinator_context=coordinator_context,
        root_handle=root_handle,
    )
    report.update({
        "status": (
            "ready"
            if all(
                value == "ready"
                for value in coverage.family_statuses.values()
            )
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
    _publish_preflight_pair_locked(
        coordinator_context=coordinator_context,
        root_handle=root_handle,
        root=generation_root,
        report_target=report_target,
        report=report,
        publication=publication,
        first_five_park_anchors={
            anchor.game_id: anchor
            for anchor in generation.verified_first_five_park_anchors
        },
        handoff_evidence_anchors={
            (anchor.game_id, anchor.pitching_team_id): anchor
            for anchor in generation.verified_handoff_evidence_anchors
        },
    )
    return report


__all__ = [
    "CALIBRATION_LOGICAL_SCHEMA_HASH",
    "CALIBRATION_LOGICAL_SCHEMA_VERSION",
    "LEGACY_CALIBRATION_LOGICAL_SCHEMA_HASH",
    "LEGACY_CALIBRATION_LOGICAL_SCHEMA_VERSION",
    "RUN_CONVERSION_MINIMUM_TRAINING_ROWS",
    "INITIAL_TRAINING_WINDOW",
    "INITIAL_VALIDATION_WINDOW",
    "CalibrationCohort",
    "CalibrationCoverage",
    "CalibrationGeneration",
    "ConversionSupportTrainingRow",
    "ConversionSupportTrainingRowV1",
    "FirstFiveTrainingRow",
    "HandoffTrainingRow",
    "HistoricalConversionEvidence",
    "VerifiedFirstFiveTrustFile",
    "VerifiedFirstFiveTrustSnapshot",
    "VerifiedTrainingPointer",
    "build_calibration_cohort",
    "build_calibration_generation",
    "calibration_row_from_dict",
    "inspect_calibration_coverage",
    "load_first_five_park_trust",
    "publish_calibration_generation",
    "resolve_training_pointer",
    "validate_calibration_generation",
]
