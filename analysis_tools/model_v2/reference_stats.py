"""Frozen, training-only reference statistics for KBO model V2."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, fields, is_dataclass
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import tempfile
from typing import Any

from analysis_tools.model_v2.sources import canonical_json_hash
from analysis_tools.model_v2.training_data import (
    FEATURE_SCHEMA_HASH,
    BullpenSegmentRow,
    TeamGameSegmentRow,
    TrainingDataError,
    TrainingDataset,
    ReferenceTrainingDataset,
    validate_training_rows,
)


KST = timezone(timedelta(hours=9))
ARTIFACT_SCHEMA_VERSION = "1.1"
REFERENCE_VERSION = "reference-stats-v1"
MAX_ARTIFACT_BYTES = 2 * 1024 * 1024
_COMMIT = re.compile(r"^[0-9a-f]{40}$")
_GIT_OBJECT = re.compile(r"^[0-9a-f]{40}$")
_SHA256 = re.compile(r"^sha256:[0-9a-f]{64}$")


class ReferenceStatsError(ValueError):
    """Reference-statistics input or artifact validation failed."""


@dataclass(frozen=True)
class TertileCutpoints:
    lower: float
    upper: float


@dataclass(frozen=True)
class RunExpectancyState:
    outs: int
    base_mask: int
    expected_runs: float
    sample_count: int


@dataclass(frozen=True)
class ReferenceMethodology:
    population: str
    traffic_definition: str
    conversion_definition: str
    quantile_rule: str
    relief_rate_definition: str
    run_expectancy_definition: str
    smoothing: str


@dataclass(frozen=True)
class ReferenceStatistics:
    artifact_schema_version: str
    reference_version: str
    generated_at: datetime
    generation_time_source: str
    generation_time_value: str
    builder_commit: str
    builder_committed_at: datetime
    builder_tree_hash: str
    builder_blob_hashes: tuple[tuple[str, str], ...]
    training_first_date: date
    training_last_date: date
    row_counts: tuple[tuple[str, int], ...]
    seasons: tuple[int, ...]
    traffic_cutpoints: TertileCutpoints
    scoreboard_conversion_cutpoints: TertileCutpoints
    league_relief_runs_per_inning: float
    run_expectancy: tuple[RunExpectancyState, ...]
    source_hashes: tuple[str, ...]
    source_hash_digest: str
    training_hash: str
    feature_schema_hash: str
    methodology: ReferenceMethodology
    content_hash: str


_METHODOLOGY = ReferenceMethodology(
    population="completed 2024-2025 KBO regular-season canonical training rows only",
    traffic_definition="full-game team H+BB+HBP",
    conversion_definition="full-game team R/max(H+BB+HBP,1)",
    quantile_rule="linear interpolation at (n-1)*p with p=1/3 and p=2/3",
    relief_rate_definition="sum bullpen-segment runs divided by sum bullpen-segment outs/3",
    run_expectancy_definition="arithmetic mean of observed runs-to-end-of-half for each official before-state",
    smoothing="none; sample_count is observed training events and every state must be present",
)


def build_reference_statistics(
    training: TrainingDataset | ReferenceTrainingDataset,
    *,
    builder_commit: str,
    generated_at: datetime,
    builder_committed_at: datetime | None = None,
    builder_tree_hash: str | None = None,
    builder_blob_hashes: tuple[tuple[str, str], ...] | None = None,
    generation_time_source: str | None = None,
    generation_time_value: str | None = None,
) -> ReferenceStatistics:
    if type(training) not in (TrainingDataset, ReferenceTrainingDataset):
        raise ReferenceStatsError("reference builder requires canonical or projected training data")
    if not _COMMIT.fullmatch(builder_commit):
        raise ReferenceStatsError("builder commit must be a full clean Git revision")
    if training.builder_commit is not None and training.builder_commit != builder_commit:
        raise ReferenceStatsError("training builder commit does not match reference builder commit")
    generated_at = _kst(generated_at, "generated_at")
    builder_committed_at = _kst(
        generated_at if builder_committed_at is None else builder_committed_at,
        "builder_committed_at",
    )
    builder_tree_hash = builder_commit if builder_tree_hash is None else builder_tree_hash
    builder_blob_hashes = builder_blob_hashes or (("analysis_tools/model_v2/reference_stats.py", builder_commit),)
    _validate_builder_identity(builder_tree_hash, builder_blob_hashes)
    if generation_time_source is None and generation_time_value is None:
        generation_time_source = "builder-commit-default"
        generation_time_value = builder_committed_at.isoformat()
    _validate_generation_time(
        generated_at, builder_committed_at, generation_time_source, generation_time_value,
    )
    projected = type(training) is ReferenceTrainingDataset
    rows = (
        (*training.full_game_rows, *training.bullpen_rows)
        if projected else training.all_rows
    )
    if not rows:
        raise ReferenceStatsError("reference calculation input is empty")
    cutoff = datetime(2026, 1, 1, tzinfo=KST)
    for row in rows:
        if row.game_date.year == 2026:
            if date(2026, 6, 19) <= row.game_date <= date(2026, 7, 9):
                raise ReferenceStatsError("2026 audit row is forbidden from reference calculation input")
            raise ReferenceStatsError("2026 row is forbidden from reference calculation input")
        if row.game_date.year not in (2024, 2025):
            raise ReferenceStatsError("reference input must contain only seasons 2024 and 2025")
        if not row.regular_season:
            raise ReferenceStatsError("reference input must contain regular-season rows only")
        if row.completion_status != "final":
            raise ReferenceStatsError("reference input must contain completed rows only")
        if row.label_available_at >= cutoff:
            raise ReferenceStatsError("row label is unavailable by the reference cutoff")
    if not projected:
        try:
            validate_training_rows(rows)
        except TrainingDataError as error:
            raise ReferenceStatsError(f"invalid/leakage training row: {error}") from error
        canonical_hash = _canonical_training_hash(training)
        if canonical_hash != training.training_hash:
            raise ReferenceStatsError("training hash does not match calculation rows")
    elif not _SHA256.fullmatch(training.training_hash):
        raise ReferenceStatsError("projected training hash is invalid")
    feature_hashes = {row.feature_schema_hash for row in rows}
    if feature_hashes != {FEATURE_SCHEMA_HASH}:
        raise ReferenceStatsError("feature schema hash mismatch")

    full_game = training.full_game_rows if projected else tuple(
        row for row in training.team_game_segments if row.segment_id == "full_game"
    )
    if not full_game:
        raise ReferenceStatsError("full-game team rows are required")
    traffic_values = [float(row.labels.traffic) for row in full_game]
    conversion_values = [row.labels.runs / max(row.labels.traffic, 1) for row in full_game]
    traffic = TertileCutpoints(_quantile(traffic_values, 1 / 3), _quantile(traffic_values, 2 / 3))
    conversion = TertileCutpoints(_quantile(conversion_values, 1 / 3), _quantile(conversion_values, 2 / 3))

    bullpen_rows = training.bullpen_rows if projected else training.bullpen_segments
    relief_outs = sum(row.labels.outs for row in bullpen_rows)
    relief_runs = sum(row.labels.runs for row in bullpen_rows)
    if relief_outs <= 0:
        raise ReferenceStatsError("positive canonical relief exposure is required")
    relief_rate = relief_runs / (relief_outs / 3.0)

    observations: dict[tuple[int, int], list[int]] = defaultdict(list)
    for row in full_game:
        for observation in row.labels.re_observations:
            if not observation.source_hashes or any(value not in row.source_hashes for value in observation.source_hashes):
                raise ReferenceStatsError("RE observation source hashes are not represented in its canonical row")
            observations[(observation.outs, observation.base_mask)].append(observation.runs_to_end)
    expected_states = {(outs, mask) for outs in range(3) for mask in range(8)}
    if set(observations) != expected_states:
        missing = sorted(expected_states - set(observations))
        raise ReferenceStatsError(f"run expectancy requires all 24 observed states; missing={missing}")
    run_expectancy = tuple(
        RunExpectancyState(outs, mask, sum(observations[(outs, mask)]) / len(observations[(outs, mask)]), len(observations[(outs, mask)]))
        for outs, mask in sorted(expected_states)
    )

    source_hashes = training.source_hashes if projected else tuple(sorted({value for row in rows for value in row.source_hashes}))
    source_digest = canonical_json_hash(list(source_hashes))
    dates = (
        [training.training_first_date, training.training_last_date]
        if projected else [row.game_date for row in rows]
    )
    base = ReferenceStatistics(
        ARTIFACT_SCHEMA_VERSION,
        REFERENCE_VERSION,
        generated_at,
        generation_time_source,
        generation_time_value,
        builder_commit,
        builder_committed_at,
        builder_tree_hash,
        builder_blob_hashes,
        min(dates),
        max(dates),
        tuple(sorted(training.row_counts.items())),
        (2024, 2025),
        traffic,
        conversion,
        relief_rate,
        run_expectancy,
        source_hashes,
        source_digest,
        training.training_hash,
        FEATURE_SCHEMA_HASH,
        _METHODOLOGY,
        "",
    )
    _validate_ranges(base)
    content_hash = canonical_json_hash(_without_content_hash(base))
    return ReferenceStatistics(**{**_field_values(base), "content_hash": content_hash})


def write_reference_statistics(
    artifact: ReferenceStatistics,
    path: str | os.PathLike[str],
    *,
    replace_existing: bool = False,
) -> Path:
    _validate_artifact(artifact)
    destination = Path(path)
    if destination.is_symlink() or (destination.exists() and not destination.is_file()):
        raise ReferenceStatsError("reference output must be a regular non-symlink file")
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.parent.is_symlink():
        raise ReferenceStatsError("reference output parent cannot be a symlink")
    data = _canonical_bytes(_jsonable(artifact)) + b"\n"
    if destination.exists():
        if destination.read_bytes() == data:
            return destination
        if not replace_existing:
            raise ReferenceStatsError(f"conflicting existing reference artifact: {destination}")
    descriptor, temporary = tempfile.mkstemp(prefix=f".{destination.name}.", dir=destination.parent)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
        _fsync_directory(destination.parent)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
    return destination


def validate_reference_statistics(
    path: str | os.PathLike[str],
    *,
    expected_builder_commit: str | None = None,
    training: TrainingDataset | None = None,
) -> ReferenceStatistics:
    source = Path(path)
    _require_regular_file(source)
    if source.stat().st_size > MAX_ARTIFACT_BYTES:
        raise ReferenceStatsError("reference artifact exceeds size limit")
    try:
        raw = json.loads(source.read_text(encoding="utf-8"), object_pairs_hook=_unique_object)
    except (UnicodeDecodeError, json.JSONDecodeError, ReferenceStatsError) as error:
        raise ReferenceStatsError(f"invalid reference JSON: {error}") from error
    artifact = _artifact_from_json(raw)
    _validate_artifact(artifact)
    if expected_builder_commit is not None and artifact.builder_commit != expected_builder_commit:
        raise ReferenceStatsError("reference builder commit provenance does not match expected builder commit")
    if training is not None:
        rebuilt = build_reference_statistics(
            training,
            builder_commit=artifact.builder_commit,
            generated_at=artifact.generated_at,
            builder_committed_at=artifact.builder_committed_at,
            builder_tree_hash=artifact.builder_tree_hash,
            builder_blob_hashes=artifact.builder_blob_hashes,
            generation_time_source=artifact.generation_time_source,
            generation_time_value=artifact.generation_time_value,
        )
        if rebuilt != artifact:
            raise ReferenceStatsError("reference content does not recompute from supplied training rows")
    return artifact


def _artifact_from_json(raw: Any) -> ReferenceStatistics:
    expected = {field.name for field in fields(ReferenceStatistics)}
    if type(raw) is not dict:
        raise ReferenceStatsError("reference artifact must be an object")
    unknown = set(raw) - expected
    missing = expected - set(raw)
    if unknown:
        raise ReferenceStatsError(f"reference artifact has unknown fields: {sorted(unknown)}")
    if missing:
        raise ReferenceStatsError(f"reference artifact is missing fields: {sorted(missing)}")
    states_raw = raw["run_expectancy"]
    if type(states_raw) is not list or len(states_raw) != 24:
        raise ReferenceStatsError("run_expectancy must contain exactly 24 states")
    states: list[RunExpectancyState] = []
    seen: set[tuple[int, int]] = set()
    for item in states_raw:
        if type(item) is not dict or set(item) != {"outs", "base_mask", "expected_runs", "sample_count"}:
            raise ReferenceStatsError("run expectancy state fields are invalid")
        state = RunExpectancyState(
            _int(item["outs"], "outs", 0, 2),
            _int(item["base_mask"], "base_mask", 0, 7),
            _finite(item["expected_runs"], "expected_runs", 0, 30),
            _int(item["sample_count"], "sample_count", 1, 10_000_000),
        )
        key = (state.outs, state.base_mask)
        if key in seen:
            raise ReferenceStatsError("duplicate run expectancy state")
        states.append(state)
        seen.add(key)
    if seen != {(outs, mask) for outs in range(3) for mask in range(8)}:
        raise ReferenceStatsError("run_expectancy must cover all 24 states")
    traffic = _cutpoints(raw["traffic_cutpoints"], "traffic cutpoints")
    conversion = _cutpoints(raw["scoreboard_conversion_cutpoints"], "scoreboard conversion cutpoints")
    methodology_raw = raw["methodology"]
    if type(methodology_raw) is not dict or set(methodology_raw) != {field.name for field in fields(ReferenceMethodology)}:
        raise ReferenceStatsError("methodology fields are invalid")
    methodology = ReferenceMethodology(**{key: _text(value, key) for key, value in methodology_raw.items()})
    row_counts_raw = raw["row_counts"]
    if type(row_counts_raw) is not dict or set(row_counts_raw) != {"starter-appearance", "team-game-segment", "reliever-appearance", "bullpen-segment"}:
        raise ReferenceStatsError("row_counts fields are invalid")
    row_counts = tuple(sorted((key, _int(value, f"row count {key}", 1, 10_000_000)) for key, value in row_counts_raw.items()))
    seasons = raw["seasons"]
    if seasons != [2024, 2025]:
        raise ReferenceStatsError("reference seasons must be [2024, 2025]")
    source_hashes = raw["source_hashes"]
    if type(source_hashes) is not list or not source_hashes or source_hashes != sorted(set(source_hashes)) or any(type(value) is not str or not _SHA256.fullmatch(value) for value in source_hashes):
        raise ReferenceStatsError("source hashes are invalid")
    return ReferenceStatistics(
        _text(raw["artifact_schema_version"], "artifact_schema_version"),
        _text(raw["reference_version"], "reference_version"),
        _timestamp(raw["generated_at"], "generated_at"),
        _text(raw["generation_time_source"], "generation_time_source"),
        _text(raw["generation_time_value"], "generation_time_value"),
        _text(raw["builder_commit"], "builder_commit"),
        _timestamp(raw["builder_committed_at"], "builder_committed_at"),
        _text(raw["builder_tree_hash"], "builder_tree_hash"),
        _builder_blob_hashes(raw["builder_blob_hashes"]),
        _date(raw["training_first_date"], "training_first_date"),
        _date(raw["training_last_date"], "training_last_date"),
        row_counts,
        (2024, 2025),
        traffic,
        conversion,
        _finite(raw["league_relief_runs_per_inning"], "league_relief_runs_per_inning", 0, 30),
        tuple(states),
        tuple(source_hashes),
        _hash(raw["source_hash_digest"], "source_hash_digest"),
        _hash(raw["training_hash"], "training_hash"),
        _hash(raw["feature_schema_hash"], "feature_schema_hash"),
        methodology,
        _hash(raw["content_hash"], "content_hash"),
    )


def _validate_artifact(artifact: ReferenceStatistics) -> None:
    if type(artifact) is not ReferenceStatistics:
        raise ReferenceStatsError("reference artifact has invalid type")
    if artifact.artifact_schema_version != ARTIFACT_SCHEMA_VERSION or artifact.reference_version != REFERENCE_VERSION:
        raise ReferenceStatsError("reference artifact schema/version mismatch")
    _kst(artifact.generated_at, "generated_at")
    _kst(artifact.builder_committed_at, "builder_committed_at")
    _validate_generation_time(
        artifact.generated_at, artifact.builder_committed_at,
        artifact.generation_time_source, artifact.generation_time_value,
    )
    if not _COMMIT.fullmatch(artifact.builder_commit):
        raise ReferenceStatsError("builder commit is invalid")
    _validate_builder_identity(artifact.builder_tree_hash, artifact.builder_blob_hashes)
    if artifact.training_first_date.year != 2024 or artifact.training_last_date.year != 2025 or artifact.training_first_date > artifact.training_last_date:
        raise ReferenceStatsError("training range must span actual 2024-2025 dates without 2026")
    if artifact.seasons != (2024, 2025):
        raise ReferenceStatsError("reference seasons are invalid")
    if len(artifact.run_expectancy) != 24 or len({(row.outs, row.base_mask) for row in artifact.run_expectancy}) != 24:
        raise ReferenceStatsError("run expectancy must contain all 24 states exactly once")
    for row in artifact.run_expectancy:
        _int(row.outs, "outs", 0, 2)
        _int(row.base_mask, "base_mask", 0, 7)
        _finite(row.expected_runs, "expected_runs", 0, 30)
        _int(row.sample_count, "sample_count", 1, 10_000_000)
    _validate_ranges(artifact)
    if artifact.source_hash_digest != canonical_json_hash(list(artifact.source_hashes)):
        raise ReferenceStatsError("source hash digest mismatch")
    if artifact.feature_schema_hash != FEATURE_SCHEMA_HASH:
        raise ReferenceStatsError("feature schema hash mismatch")
    expected_content = canonical_json_hash(_without_content_hash(artifact))
    if artifact.content_hash != expected_content:
        raise ReferenceStatsError("reference content hash mismatch")


def _validate_generation_time(
    generated_at: datetime,
    builder_committed_at: datetime,
    source: str,
    value: str,
) -> None:
    if source not in {"explicit-cli", "source-date-epoch", "builder-commit-default"}:
        raise ReferenceStatsError("generation time source is invalid")
    if type(value) is not str or not value or len(value) > 128:
        raise ReferenceStatsError("generation time value is invalid")
    try:
        if source == "source-date-epoch":
            expected = datetime.fromtimestamp(int(value), timezone.utc).astimezone(KST)
        else:
            expected = datetime.fromisoformat(value)
            if expected.tzinfo is None:
                raise ValueError
            expected = expected.astimezone(KST)
    except (ValueError, OverflowError, OSError) as error:
        raise ReferenceStatsError("generation time value is invalid") from error
    if expected != generated_at:
        raise ReferenceStatsError("generation time provenance does not reproduce generated_at")
    if source == "builder-commit-default" and expected != builder_committed_at:
        raise ReferenceStatsError("default generation time must equal builder commit time")


def _builder_blob_hashes(value: Any) -> tuple[tuple[str, str], ...]:
    if type(value) is not list or not value or len(value) > 32:
        raise ReferenceStatsError("builder blob hashes must be a nonempty bounded array")
    result: list[tuple[str, str]] = []
    for item in value:
        if type(item) is not list or len(item) != 2:
            raise ReferenceStatsError("builder blob hash entry is invalid")
        result.append((_text(item[0], "builder blob path"), _text(item[1], "builder blob hash")))
    values = tuple(result)
    _validate_builder_identity("0" * 40, values)
    return values


def _validate_builder_identity(tree_hash: str, blob_hashes: tuple[tuple[str, str], ...]) -> None:
    if type(tree_hash) is not str or not _GIT_OBJECT.fullmatch(tree_hash):
        raise ReferenceStatsError("builder tree hash is invalid")
    if type(blob_hashes) is not tuple or not blob_hashes or len(blob_hashes) > 32:
        raise ReferenceStatsError("builder blob hashes are invalid")
    checked: list[tuple[str, str]] = []
    for path, digest in blob_hashes:
        if (
            type(path) is not str or not path or len(path) > 256
            or path.startswith("/") or ".." in Path(path).parts
            or type(digest) is not str or not _GIT_OBJECT.fullmatch(digest)
        ):
            raise ReferenceStatsError("builder blob hash entry is invalid")
        checked.append((path, digest))
    if checked != sorted(set(checked)):
        raise ReferenceStatsError("builder blob hashes must be unique and sorted")


def _validate_ranges(artifact: ReferenceStatistics) -> None:
    for label, cutpoints, maximum in (
        ("traffic", artifact.traffic_cutpoints, 100),
        ("scoreboard conversion", artifact.scoreboard_conversion_cutpoints, 30),
    ):
        lower = _finite(cutpoints.lower, f"{label} lower", 0, maximum)
        upper = _finite(cutpoints.upper, f"{label} upper", 0, maximum)
        if lower > upper:
            raise ReferenceStatsError(f"{label} lower cutpoint exceeds upper cutpoint")
    _finite(artifact.league_relief_runs_per_inning, "league relief runs per inning", 0, 30)


def _canonical_training_hash(training: TrainingDataset) -> str:
    return training.with_rows(training.all_rows).training_hash


def _quantile(values: list[float], probability: float) -> float:
    if not values:
        raise ReferenceStatsError("quantile input is empty")
    ordered = sorted(_finite(value, "quantile value", 0, 1_000_000) for value in values)
    position = (len(ordered) - 1) * probability
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    fraction = position - lower
    return ordered[lower] + (ordered[upper] - ordered[lower]) * fraction


def _cutpoints(value: Any, label: str) -> TertileCutpoints:
    if type(value) is not dict or set(value) != {"lower", "upper"}:
        raise ReferenceStatsError(f"{label} fields are invalid")
    return TertileCutpoints(_finite(value["lower"], f"{label} lower", 0, 1_000_000), _finite(value["upper"], f"{label} upper", 0, 1_000_000))


def _without_content_hash(artifact: ReferenceStatistics) -> dict[str, Any]:
    value = _jsonable(artifact)
    del value["content_hash"]
    return value


def _field_values(value: Any) -> dict[str, Any]:
    return {field.name: getattr(value, field.name) for field in fields(value)}


def _jsonable(value: Any) -> Any:
    if is_dataclass(value):
        result = {field.name: _jsonable(getattr(value, field.name)) for field in fields(value)}
        if type(value) is ReferenceStatistics:
            result["row_counts"] = {key: count for key, count in value.row_counts}
        return result
    if isinstance(value, dict):
        return {key: _jsonable(item) for key, item in sorted(value.items())}
    if isinstance(value, (tuple, list)):
        return [_jsonable(item) for item in value]
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if value is None or type(value) in (str, int, float, bool):
        if type(value) is float and not math.isfinite(value):
            raise ReferenceStatsError("non-finite number is forbidden")
        return value
    raise ReferenceStatsError(f"unsupported reference value: {type(value).__name__}")


def _canonical_bytes(value: Any) -> bytes:
    return json.dumps(_jsonable(value), ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ReferenceStatsError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _kst(value: datetime, label: str) -> datetime:
    if type(value) is not datetime or value.tzinfo is None or value.utcoffset() != timedelta(hours=9):
        raise ReferenceStatsError(f"{label} must be timezone-aware KST")
    return value


def _timestamp(value: Any, label: str) -> datetime:
    if type(value) is not str:
        raise ReferenceStatsError(f"{label} must be an ISO timestamp")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as error:
        raise ReferenceStatsError(f"{label} must be an ISO timestamp") from error
    return _kst(parsed, label)


def _date(value: Any, label: str) -> date:
    if type(value) is not str:
        raise ReferenceStatsError(f"{label} must be an ISO date")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as error:
        raise ReferenceStatsError(f"{label} must be an ISO date") from error
    if parsed.isoformat() != value:
        raise ReferenceStatsError(f"{label} must be an ISO date")
    return parsed


def _text(value: Any, label: str) -> str:
    if type(value) is not str or not value or len(value) > 2048:
        raise ReferenceStatsError(f"{label} must be bounded nonempty text")
    return value


def _hash(value: Any, label: str) -> str:
    value = _text(value, label)
    if not _SHA256.fullmatch(value):
        raise ReferenceStatsError(f"{label} must be a sha256 value")
    return value


def _int(value: Any, label: str, minimum: int, maximum: int) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ReferenceStatsError(f"{label} is impossible or out of range")
    return value


def _finite(value: Any, label: str, minimum: float, maximum: float) -> float:
    if type(value) not in (int, float) or type(value) is bool or not math.isfinite(float(value)) or not minimum <= float(value) <= maximum:
        raise ReferenceStatsError(f"{label} must be finite and in range")
    return float(value)


def _require_regular_file(path: Path) -> None:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError as error:
        raise ReferenceStatsError(f"reference artifact does not exist: {path}") from error
    if stat.S_ISLNK(mode) or not stat.S_ISREG(mode):
        raise ReferenceStatsError("reference artifact must be a regular non-symlink file")


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


__all__ = [
    "ReferenceStatistics", "ReferenceStatsError", "build_reference_statistics",
    "validate_reference_statistics", "write_reference_statistics",
]
