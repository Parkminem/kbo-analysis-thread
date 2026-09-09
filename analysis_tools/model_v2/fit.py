"""Leakage-safe walk-forward fitting for the KBO V2 training contracts."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, fields
from datetime import date, datetime, timedelta, timezone
import hashlib
import importlib.metadata
import json
import math
from pathlib import Path
import platform
import re
import statistics
import subprocess
from typing import Any

from analysis_tools.model_v2.schemas import FittedArtifact
from analysis_tools.model_v2.starter import (
    PITCHER_ONLY_RATIO_SAFETY_MAX,
    PITCHER_ONLY_RATIO_SAFETY_MIN,
)
from analysis_tools.model_v2.v1_shadow import shadow_start_time
from analysis_tools.model_v2.training_data import (
    FEATURE_SCHEMA_HASH,
    BullpenSegmentRow,
    RelieverAppearanceRow,
    StarterAppearanceRow,
    TeamGameSegmentRow,
    TrainingDataset,
    TrainingDataError,
    TrainingRow,
    _jsonable,
    _row_from_json,
    validate_training_rows,
)


KST = timezone(timedelta(hours=9))
MODEL_VERSION = "kbo-v2-fit-v1"
FIT_SCHEMA_VERSION = "1.1"
AUDIT_WINDOW = (date(2026, 6, 19), date(2026, 7, 9))
_SHA256 = re.compile(r"^sha256:[0-9a-f]{64}$")
_COMMIT = re.compile(r"^[0-9a-f]{40}$")
_MARKET_COLUMNS = frozenset({"odds", "payout", "line_movement", "price", "market"})
_STARTER_RATIO_SCHEMA_VERSION = "starter-pitcher-ratio-bounds.v2"
_STARTER_RATIO_METHOD = "median-normalized-linear-quantile-v1"
_STARTER_RATIO_SOURCE_FEATURES = (
    "prior_appearances",
    "prior_batters_faced",
    "prior_hits",
    "prior_walks_hbp",
    "prior_runs",
)
_STARTER_RATIO_MINIMUM_SAMPLE = 20
_STARTER_RATIO_MINIMUM_UNIQUE_PITCHERS = 5
_STARTER_RATIO_LOWER_QUANTILE = 0.10
_STARTER_RATIO_UPPER_QUANTILE = 0.90
class FeatureLeakageError(ValueError):
    """Raised when a candidate row cannot be used for fitting or tuning."""


@dataclass(frozen=True)
class WalkForwardFold:
    """One chronological validation block, identified by canonical game IDs."""

    train_ids: tuple[str, ...]
    validation_ids: tuple[str, ...]
    cutoff: datetime

    @property
    def train_game_ids(self) -> tuple[str, ...]:
        return self.train_ids

    @property
    def validation_game_ids(self) -> tuple[str, ...]:
        return self.validation_ids


Fold = WalkForwardFold


def _field_names(model_type: type[Any]) -> tuple[str, ...]:
    return tuple(field.name for field in fields(model_type))


FEATURE_ALLOWLISTS = {
    "starter-appearance": (
        "prior_appearances",
        "prior_outs",
        "prior_batters_faced",
        "prior_hits",
        "prior_walks_hbp",
        "prior_home_runs",
        "prior_strikeouts",
        "prior_runs",
        "prior_evidence",
    ),
    "team-game-segment": (
        "prior_games",
        "prior_traffic",
        "prior_runs",
        "prior_evidence",
        "pitch_responses",
        "velocity_responses",
        "pitch_response_quality",
        "pitch_response_unavailable_reason",
        "pitch_response_evidence",
        "pitch_response_event_count",
    ),
    "reliever-appearance": (
        "prior_appearances",
        "prior_outs",
        "prior_runs",
        "prior_inherited_runners",
        "prior_evidence",
    ),
    "bullpen-segment": (
        "prior_segments",
        "prior_outs",
        "prior_runs",
        "prior_evidence",
    ),
}

LABEL_ALLOWLISTS = {
    "starter-appearance": (
        "outs",
        "batters_faced",
        "hits",
        "walks",
        "hit_by_pitch",
        "walks_hbp",
        "home_runs",
        "strikeouts",
        "runs",
        "exit_before_4",
        "exit_before_5",
        "exit_before_6",
    ),
    "team-game-segment": (
        "traffic",
        "hits",
        "walks",
        "hit_by_pitch",
        "extra_base_hits",
        "home_runs",
        "gdp",
        "lob",
        "runs",
        "re_observations",
    ),
    "reliever-appearance": (
        "role",
        "tier_evidence",
        "entry_inning",
        "pitches",
        "inherited_runners",
        "runs",
    ),
    "bullpen-segment": (
        "outs",
        "innings",
        "role_mixture",
        "runs",
        "leverage_band",
    ),
}


def _canonical_bytes(value: Any) -> bytes:
    return json.dumps(
        _jsonable(value), sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("utf-8")


def _sha256(value: Any) -> str:
    return "sha256:" + hashlib.sha256(_canonical_bytes(value)).hexdigest()


def _kst(value: datetime, label: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() != timedelta(hours=9):
        raise FeatureLeakageError(f"{label} must be a KST-aware timestamp")
    return value


def _reject_market_keys(value: Any, path: str = "row") -> None:
    if isinstance(value, Mapping):
        for key, nested in value.items():
            if str(key).casefold() in _MARKET_COLUMNS:
                raise FeatureLeakageError(f"market column is not allowed: {path}.{key}")
            _reject_market_keys(nested, f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, nested in enumerate(value):
            _reject_market_keys(nested, f"{path}[{index}]")


def _coerce_rows(rows: Iterable[TrainingRow | Mapping[str, Any]] | TrainingDataset) -> tuple[TrainingRow, ...]:
    if isinstance(rows, TrainingDataset):
        values: tuple[Any, ...] = rows.all_rows
    else:
        values = tuple(rows)
    converted: list[TrainingRow] = []
    for value in values:
        if isinstance(value, Mapping):
            _reject_market_keys(value)
            try:
                value = _row_from_json(dict(value))
            except (TrainingDataError, TypeError, ValueError) as error:
                raise FeatureLeakageError(str(error)) from error
        converted.append(value)
    try:
        return validate_training_rows(converted)
    except (TrainingDataError, TypeError, ValueError) as error:
        raise FeatureLeakageError(str(error)) from error


def _source_hashes(known_source_hashes: Iterable[str] | None, rows: Sequence[TrainingRow]) -> set[str]:
    if known_source_hashes is None:
        return {source_hash for row in rows for source_hash in row.source_hashes}
    result = set(known_source_hashes)
    if any(type(value) is not str or not _SHA256.fullmatch(value) for value in result):
        raise FeatureLeakageError("known source hashes must be verified SHA-256 values")
    return result


def _prospective_ids(ledger: Iterable[Any] | None) -> set[str]:
    result: set[str] = set()
    for item in ledger or ():
        if isinstance(item, str):
            result.add(item)
        elif isinstance(item, Mapping):
            for key in ("game_id", "natural_key", "id"):
                value = item.get(key)
                if isinstance(value, str):
                    result.add(value)
        else:
            for key in ("game_id", "natural_key"):
                value = getattr(item, key, None)
                if isinstance(value, str):
                    result.add(value)
    return result


def validate_fit_inputs(
    rows: Iterable[TrainingRow | Mapping[str, Any]] | TrainingDataset,
    *,
    known_source_hashes: Iterable[str] | None = None,
    prospective_ids: Iterable[Any] | None = None,
    audit_window: tuple[date, date] | None = AUDIT_WINDOW,
    shadow_start: Mapping[str, Any] | str | Path | None = None,
) -> tuple[TrainingRow, ...]:
    """Validate Task 7 rows before fitting or selecting tuning parameters."""

    validated = _coerce_rows(rows)
    if shadow_start is not None:
        epoch_start = shadow_start_time(shadow_start)
        validated = tuple(
            row for row in validated if row.scheduled_first_pitch < epoch_start
        )
    sidecar_hashes = None
    if isinstance(rows, TrainingDataset) and rows.source_hash_ledger:
        sidecar_hashes = {
            source_hash
            for source_set in rows.source_hash_ledger
            for source_hash in source_set.source_hashes
        }
    known = _source_hashes(
        known_source_hashes if known_source_hashes is not None else sidecar_hashes,
        validated,
    )
    enrolled = _prospective_ids(prospective_ids)
    starter_samples: dict[tuple[str, str], str] = {}
    for row in validated:
        if row.row_family not in FEATURE_ALLOWLISTS:
            raise FeatureLeakageError(f"row family is not declared: {row.row_family}")
        if tuple(_field_names(type(row.features))) != FEATURE_ALLOWLISTS[row.row_family]:
            raise FeatureLeakageError(f"feature allow-list mismatch for {row.row_family}")
        if tuple(_field_names(type(row.labels))) != LABEL_ALLOWLISTS[row.row_family]:
            raise FeatureLeakageError(f"label allow-list mismatch for {row.row_family}")
        if row.feature_as_of >= row.scheduled_first_pitch:
            raise FeatureLeakageError(f"future feature timestamp: {row.natural_key}")
        if row.label_availability_quality == "quarantined_ambiguous_relay_timing":
            raise FeatureLeakageError(f"label availability is unavailable: {row.natural_key}")
        if any(source_hash not in known for source_hash in row.source_hashes):
            raise FeatureLeakageError(f"unknown source hash: {row.natural_key}")
        if row.game_id in enrolled or row.natural_key in enrolled:
            raise FeatureLeakageError(f"prospective ID cannot enter fitting: {row.game_id}")
        if audit_window is not None and audit_window[0] <= row.game_date <= audit_window[1]:
            raise FeatureLeakageError(f"audit-window row cannot enter tuning: {row.game_id}")
        if row.row_family == "starter-appearance":
            sample_key = (row.game_id, row.team_id)
            if sample_key in starter_samples:
                raise FeatureLeakageError(
                    "duplicate starter game-team sample: "
                    f"{row.game_id}/{row.team_id}"
                )
            starter_samples[sample_key] = row.player_id
    return tuple(sorted(validated, key=lambda row: (row.scheduled_first_pitch, row.natural_key)))


@dataclass(frozen=True)
class _GameInfo:
    game_id: str
    game_date: date
    first_pitch: datetime
    label_available_at: datetime


def _games(rows: Sequence[TrainingRow]) -> dict[str, _GameInfo]:
    grouped: dict[str, list[TrainingRow]] = defaultdict(list)
    for row in rows:
        grouped[row.game_id].append(row)
    result = {}
    for game_id, game_rows in grouped.items():
        first_pitches = {row.scheduled_first_pitch for row in game_rows}
        dates = {row.game_date for row in game_rows}
        if len(first_pitches) != 1 or len(dates) != 1:
            raise FeatureLeakageError(f"game rows disagree on date: {game_id}")
        result[game_id] = _GameInfo(
            game_id,
            next(iter(dates)),
            next(iter(first_pitches)),
            max(row.label_available_at for row in game_rows),
        )
    return result


def _month_start(game_date: date) -> datetime:
    return datetime(game_date.year, game_date.month, 1, tzinfo=KST)


def calendar_walk_forward(
    rows: Sequence[TrainingRow | Mapping[str, Any]], *, minimum_games: int = 30
) -> tuple[WalkForwardFold, ...]:
    """Build deterministic KST calendar-month validation folds.

    Undersized months are accumulated with following months. A fold is emitted
    only once it has a complete historical training prefix.
    """

    if type(minimum_games) is not int or minimum_games <= 0:
        raise ValueError("minimum_games must be a positive integer")
    validated = validate_fit_inputs(rows, audit_window=None)
    games = _games(validated)
    by_month: dict[tuple[int, int], list[str]] = defaultdict(list)
    for game_id, info in games.items():
        by_month[(info.game_date.year, info.game_date.month)].append(game_id)
    for game_ids in by_month.values():
        game_ids.sort(key=lambda game_id: (games[game_id].first_pitch, game_id))

    folds: list[WalkForwardFold] = []
    pending: list[str] = []
    for month in sorted(by_month):
        if not pending:
            pending_start = month
        pending.extend(by_month[month])
        if len(pending) < minimum_games:
            continue
        cutoff = _month_start(date(pending_start[0], pending_start[1], 1))
        train_ids = tuple(sorted(
            (
                game_id
                for game_id, info in games.items()
                if info.game_date < cutoff.date() and info.label_available_at < cutoff
            ),
            key=lambda game_id: (games[game_id].first_pitch, game_id),
        ))
        validation_ids = tuple(sorted(pending, key=lambda game_id: (games[game_id].first_pitch, game_id)))
        if train_ids:
            folds.append(WalkForwardFold(train_ids, validation_ids, cutoff))
        pending = []
    return tuple(folds)


def _numeric_fields(value: Any, allowed: Sequence[str]) -> dict[str, float]:
    result = {}
    for name in allowed:
        field_value = getattr(value, name)
        if type(field_value) in (int, float, bool):
            result[name] = float(field_value)
    return result


def _mean(values: Iterable[float]) -> dict[str, float]:
    buckets: dict[str, list[float]] = defaultdict(list)
    for name, value in values:
        buckets[name].append(value)
    return {name: sum(items) / len(items) for name, items in sorted(buckets.items())}


def _library_versions() -> dict[str, str]:
    versions = {"python": platform.python_version()}
    for package in ("pydantic", "scikit-learn", "pyarrow"):
        try:
            versions[package] = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            versions[package] = "unavailable"
    return versions


def _git_commit() -> str:
    try:
        value = subprocess.check_output(
            ("git", "rev-parse", "HEAD"), stderr=subprocess.DEVNULL, text=True
        ).strip()
    except (OSError, subprocess.CalledProcessError):
        value = "0" * 40
    return value if _COMMIT.fullmatch(value) else "0" * 40


def fit_model(
    rows: Iterable[TrainingRow | Mapping[str, Any]] | TrainingDataset,
    *,
    known_source_hashes: Iterable[str] | None = None,
    prospective_ids: Iterable[Any] | None = None,
    fitted_at: datetime | None = None,
    generated_at: datetime | None = None,
    seed: int = 20260714,
    git_commit: str | None = None,
    selected_prior_strengths: Mapping[str, float] | None = None,
    shadow_start: Mapping[str, Any] | str | Path | None = None,
    enrollment_ledger: Iterable[Any] | None = None,
) -> FittedArtifact:
    """Fit deterministic baseline estimators and return a content-addressed contract."""

    source_dataset = rows if isinstance(rows, TrainingDataset) and shadow_start is None else None
    enrolled_ids = set(_prospective_ids(prospective_ids))
    enrolled_ids.update(_prospective_ids(enrollment_ledger))
    validated = validate_fit_inputs(
        rows,
        known_source_hashes=known_source_hashes,
        prospective_ids=enrolled_ids,
        shadow_start=shadow_start,
    )
    if not validated:
        raise FeatureLeakageError("at least one training row is required")
    if type(seed) is not int:
        raise TypeError("seed must be an integer")
    fit_time = _kst(fitted_at or datetime.now(KST), "fitted_at")
    generated_time = _kst(generated_at or fit_time, "generated_at")
    training_started = min(row.scheduled_first_pitch for row in validated)
    training_ended = max(row.scheduled_first_pitch for row in validated)
    if training_ended >= fit_time:
        raise FeatureLeakageError("training rows must precede fitted_at")

    estimators: dict[str, dict[str, Any]] = {}
    for family in FEATURE_ALLOWLISTS:
        family_rows = [row for row in validated if row.row_family == family]
        feature_values = [
            (name, value)
            for row in family_rows
            for name, value in _numeric_fields(row.features, FEATURE_ALLOWLISTS[family]).items()
        ]
        label_values = [
            (name, value)
            for row in family_rows
            for name, value in _numeric_fields(row.labels, LABEL_ALLOWLISTS[family]).items()
        ]
        estimators[family] = {
            "feature_names": list(FEATURE_ALLOWLISTS[family]),
            "label_names": list(LABEL_ALLOWLISTS[family]),
            "feature_means": _mean(feature_values),
            "label_means": _mean(label_values),
            "row_count": len(family_rows),
        }

    prior_strengths = dict(selected_prior_strengths or {
        "empirical_bayes_k": 40.0,
        "ewma_half_life_days": 14.0,
    })
    parameters = {
        "fit_schema_version": FIT_SCHEMA_VERSION,
        "feature_schema_version": "2.0",
        "feature_allowlists": {key: list(value) for key, value in FEATURE_ALLOWLISTS.items()},
        "label_allowlists": {key: list(value) for key, value in LABEL_ALLOWLISTS.items()},
        "transformations": {
            "scalar_features": "arithmetic_mean_by_row_family",
            "non_scalar_features": "retained_in_schema_but_not_averaged",
        },
        "selected_prior_strengths": prior_strengths,
        "estimators": estimators,
        "starter_pitcher_ratio_bounds": _fit_starter_pitcher_ratio_bounds(
            validated
        ),
    }
    all_source_hashes = tuple(sorted({source_hash for row in validated for source_hash in row.source_hashes}))
    # The artifact contract intentionally bounds inline source references. The
    # canonical training hash plus this set digest preserve full-set identity.
    source_hashes = all_source_hashes[:256]
    source_hash_set_hash = _sha256(all_source_hashes)
    training_data_hash = (
        source_dataset.training_hash
        if source_dataset is not None
        else _sha256({
            "feature_schema_hash": FEATURE_SCHEMA_HASH,
            "rows": [_jsonable(row) for row in validated],
        })
    )
    parameter_hash = _sha256(parameters)
    resolved_git_commit = git_commit if git_commit is not None else _git_commit()
    if not _COMMIT.fullmatch(resolved_git_commit):
        raise FeatureLeakageError("git_commit must be a full Git SHA-1")
    provenance = {
        "schema_version": FIT_SCHEMA_VERSION,
        "seed": seed,
        "library_versions": _library_versions(),
        "git_commit": resolved_git_commit,
        "source_hash_count": len(all_source_hashes),
        "source_hash_set_hash": source_hash_set_hash,
        "training_date_range": {
            "start": training_started.date().isoformat(),
            "end": training_ended.date().isoformat(),
        },
        "row_count": len(validated),
    }
    metrics = {
        "provenance": provenance,
        "row_counts": {
            family: sum(row.row_family == family for row in validated)
            for family in FEATURE_ALLOWLISTS
        },
    }
    reference_stats_revision = _sha256({
        "feature_schema_hash": FEATURE_SCHEMA_HASH,
        "prior_strengths": prior_strengths,
    })
    try:
        return FittedArtifact.model_validate({
            "schema_version": "2.0",
            "model_version": MODEL_VERSION,
            "generated_at": generated_time,
            "fitted_at": fit_time,
            "training_started_at": training_started,
            "training_ended_at": training_ended,
            "feature_schema_hash": FEATURE_SCHEMA_HASH,
            "parameter_hash": parameter_hash,
            "training_data_hash": training_data_hash,
            "source_hashes": source_hashes,
            "reference_stats_revision": reference_stats_revision,
            "parameters": parameters,
            "metrics": metrics,
        })
    except ValueError as error:
        raise FeatureLeakageError(str(error)) from error


def _fit_starter_pitcher_ratio_bounds(
    rows: Sequence[TrainingRow],
) -> dict[str, Any]:
    """Fit robust operational bounds from as-of starter priors only."""

    starter_rows = [
        row for row in rows if row.row_family == "starter-appearance"
    ]
    traffic_rates: list[float] = []
    damage_rates: list[float] = []
    for row in starter_rows:
        features = row.features
        appearances = features.prior_appearances
        batters_faced = features.prior_batters_faced
        traffic = features.prior_hits + features.prior_walks_hbp
        runs = features.prior_runs
        if appearances <= 0:
            continue
        if batters_faced > 0:
            traffic_rate = traffic / batters_faced
            if math.isfinite(traffic_rate):
                traffic_rates.append(traffic_rate)
        if traffic > 0:
            damage_rate = runs / traffic
            if math.isfinite(damage_rate):
                damage_rates.append(damage_rate)

    sample_counts = {
        "unique_game_team": len(
            {(row.game_id, row.team_id) for row in starter_rows}
        ),
        "unique_pitchers": len({row.player_id for row in starter_rows}),
        "traffic": len(traffic_rates),
        "damage": len(damage_rates),
    }
    minimum_sample_sizes = {
        "unique_game_team": _STARTER_RATIO_MINIMUM_SAMPLE,
        "unique_pitchers": _STARTER_RATIO_MINIMUM_UNIQUE_PITCHERS,
        "traffic": _STARTER_RATIO_MINIMUM_SAMPLE,
        "damage": _STARTER_RATIO_MINIMUM_SAMPLE,
    }
    contract: dict[str, Any] = {
        "schema_version": _STARTER_RATIO_SCHEMA_VERSION,
        "status": "unavailable_insufficient_sample",
        "method": _STARTER_RATIO_METHOD,
        "source_family": "starter-appearance",
        "source_features": list(_STARTER_RATIO_SOURCE_FEATURES),
        "minimum_sample_sizes": minimum_sample_sizes,
        "sample_counts": sample_counts,
        "lower_quantile": _STARTER_RATIO_LOWER_QUANTILE,
        "upper_quantile": _STARTER_RATIO_UPPER_QUANTILE,
        "safety_domain": {
            "lower": PITCHER_ONLY_RATIO_SAFETY_MIN,
            "upper": PITCHER_ONLY_RATIO_SAFETY_MAX,
        },
        "reference_rates": None,
        "traffic": None,
        "damage": None,
    }
    if any(
        sample_counts[name] < minimum
        for name, minimum in minimum_sample_sizes.items()
    ):
        return contract

    traffic_reference = float(statistics.median(traffic_rates))
    damage_reference = float(statistics.median(damage_rates))
    if traffic_reference <= 0.0 or damage_reference <= 0.0:
        return contract
    traffic_ratios = [value / traffic_reference for value in traffic_rates]
    damage_ratios = [value / damage_reference for value in damage_rates]

    def fitted_bounds(values: Sequence[float]) -> dict[str, float]:
        lower = max(
            PITCHER_ONLY_RATIO_SAFETY_MIN,
            min(1.0, _linear_quantile(values, _STARTER_RATIO_LOWER_QUANTILE)),
        )
        upper = min(
            PITCHER_ONLY_RATIO_SAFETY_MAX,
            max(1.0, _linear_quantile(values, _STARTER_RATIO_UPPER_QUANTILE)),
        )
        return {"lower": float(lower), "upper": float(upper)}

    contract.update(
        {
            "status": "fitted",
            "reference_rates": {
                "traffic": traffic_reference,
                "damage": damage_reference,
            },
            "traffic": fitted_bounds(traffic_ratios),
            "damage": fitted_bounds(damage_ratios),
        }
    )
    return contract


def _linear_quantile(values: Sequence[float], quantile: float) -> float:
    ordered = sorted(float(value) for value in values)
    if not ordered:
        raise FeatureLeakageError("cannot fit a quantile from an empty sample")
    position = (len(ordered) - 1) * quantile
    lower_index = math.floor(position)
    upper_index = math.ceil(position)
    if lower_index == upper_index:
        return ordered[lower_index]
    fraction = position - lower_index
    return ordered[lower_index] + fraction * (
        ordered[upper_index] - ordered[lower_index]
    )


def serialize_fitted_artifact(artifact: FittedArtifact) -> bytes:
    """Serialize the authoritative fitted contract using canonical JSON."""

    if not isinstance(artifact, FittedArtifact):
        artifact = FittedArtifact.model_validate(artifact)
    return _canonical_bytes(artifact.model_dump(mode="json")) + b"\n"


def fitted_artifact_hash(artifact: FittedArtifact) -> str:
    return "sha256:" + hashlib.sha256(serialize_fitted_artifact(artifact)).hexdigest()


def write_fitted_artifact(root: str | Path, artifact: FittedArtifact) -> Path:
    """Write a JSON artifact under its content hash, rejecting conflicting bytes."""

    directory = Path(root)
    directory.mkdir(parents=True, exist_ok=True)
    digest = fitted_artifact_hash(artifact)
    target = directory / f"{digest.removeprefix('sha256:')}.json"
    payload = serialize_fitted_artifact(artifact)
    if target.exists() and target.read_bytes() != payload:
        raise FileExistsError(f"content-addressed artifact conflict: {target}")
    if not target.exists():
        target.write_bytes(payload)
    return target


def load_training_rows(path: str | Path) -> tuple[TrainingRow, ...]:
    """Load canonical Task 7 JSONL rows and apply the strict row contract."""

    values: list[TrainingRow] = []
    try:
        with Path(path).open(encoding="utf-8") as handle:
            for line_number, line in enumerate(handle, 1):
                if not line.strip():
                    continue
                try:
                    values.append(_row_from_json(json.loads(line)))
                except (json.JSONDecodeError, TrainingDataError, TypeError, ValueError) as error:
                    raise FeatureLeakageError(f"invalid training row line {line_number}: {error}") from error
        return validate_fit_inputs(values, audit_window=None)
    except OSError as error:
        raise FeatureLeakageError(f"cannot read training rows: {path}") from error


__all__ = [
    "AUDIT_WINDOW",
    "FEATURE_ALLOWLISTS",
    "FIT_SCHEMA_VERSION",
    "Fold",
    "LABEL_ALLOWLISTS",
    "FeatureLeakageError",
    "WalkForwardFold",
    "calendar_walk_forward",
    "fit_model",
    "fitted_artifact_hash",
    "load_training_rows",
    "serialize_fitted_artifact",
    "validate_fit_inputs",
    "write_fitted_artifact",
]
