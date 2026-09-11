"""Training-only first-five scoring-share calibration artifact."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import random
import re
import stat
import subprocess
import time
from types import MappingProxyType
from typing import Any, Iterable, Mapping, Sequence

from analysis_tools.model_v2.calibration_data import (
    INITIAL_TRAINING_WINDOW,
    FirstFiveTrainingRow,
    MAX_CALIBRATION_POINTER_BYTES,
    MAX_JSON_BYTES,
    VerifiedFirstFiveTrustFile,
)
from analysis_tools.model_v2.training_data import MAX_PARQUET_FILE_BYTES
from analysis_tools.model_v2.training_store import (
    RootHandle,
    TrainingStoreError,
    open_regular_at,
    open_root_handle,
    read_descriptor,
    verify_entry,
)


SCHEMA_VERSION = "first-five-calibration.v1"
BOOTSTRAP_SAMPLES = 2_000
MINIMUM_ELIGIBLE_GAMES = 30
CALIBRATION_BUILDER_FILES = (
    "analysis_tools/model_v2/calibration_data.py",
    "analysis_tools/model_v2/cli.py",
    "analysis_tools/model_v2/first_five_calibration.py",
    "tools/model_v2.py",
    "analysis_tools/model_v2/training_data.py",
    "analysis_tools/model_v2/training_store.py",
    "analysis_tools/model_v2/sources.py",
    "analysis_tools/model_v2/config.py",
    "analysis_tools/model_v2/live_input.py",
    "analysis_tools/model_v2/offense.py",
    "analysis_tools/model_v2/live_priors.py",
    "analysis_tools/model_v2/live_sources.py",
    "analysis_tools/model_v2/schemas.py",
    "analysis_tools/model_v2/snapshots.py",
    "analysis_tools/pregame_pipeline/publisher.py",
)
_MINIMUM_SPLIT_LEVEL_ROWS = 20
_MINIMUM_FORWARD_GAIN = 0.0005
_MINIMUM_POSITIVE_FOLD_SHARE = 2 / 3
_MINIMUM_SIGN_STABILITY = 0.75
_SHRINKAGE_CANDIDATES = (5.0, 15.0, 30.0, 60.0)
_MINIMUM_CONFIDENCE_CANDIDATES = (0.25, 0.4, 0.55, 0.7)
_MAX_CONFIG_BYTES = 1024 * 1024
_INPUT_READ_CHUNK_BYTES = 1024 * 1024
_CONFIDENCE_ERROR_SCALE = 0.25
_SHA256 = re.compile(r"^sha256:[0-9a-f]{64}$")
_COMMIT = re.compile(r"^[0-9a-f]{40}$")
_REVISION = re.compile(r"^[0-9a-f]{7,40}$")
_SPLIT_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_SPLIT_ATTRIBUTES = ("park_id", "starter_entry_band")
_FIELDS = frozenset(
    {
        "schema_version",
        "created_at",
        "training_start",
        "training_end",
        "source_sha256",
        "eligible_games",
        "global_first_five_share",
        "bootstrap_standard_error",
        "calibration_confidence",
        "minimum_calibration_confidence",
        "park_adjustments",
        "starter_entry_band_adjustments",
        "shrinkage_strength",
        "share_min",
        "share_max",
        "implementation_revision",
        "sha256",
    }
)


class FirstFiveCalibrationFitError(ValueError):
    """The verified training cohort is not sufficient for fitting."""


class FirstFiveCalibrationRevisionError(FirstFiveCalibrationFitError):
    """The requested implementation revision is not a real Git commit."""


@dataclass(frozen=True)
class FirstFiveCalibration:
    schema_version: str
    created_at: datetime
    training_start: date
    training_end: date
    source_sha256: tuple[str, ...]
    eligible_games: int
    global_first_five_share: float
    bootstrap_standard_error: float
    calibration_confidence: float
    minimum_calibration_confidence: float
    park_adjustments: Mapping[str, float]
    starter_entry_band_adjustments: Mapping[str, float]
    shrinkage_strength: float
    share_min: float
    share_max: float
    implementation_revision: str
    sha256: str

    def effective_share(
        self,
        park_id: str | None,
        starter_entry_band: str | None,
    ) -> float:
        value = self.global_first_five_share
        if park_id is not None:
            value += self.park_adjustments.get(park_id, 0.0)
        if starter_entry_band is not None:
            value += self.starter_entry_band_adjustments.get(
                starter_entry_band, 0.0
            )
        return min(self.share_max, max(self.share_min, value))


def _canonical_bytes(value: Mapping[str, Any]) -> bytes:
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError) as error:
        raise ValueError(f"first-five artifact is not canonical JSON: {error}") from error


def _payload_hash(value: Mapping[str, Any]) -> str:
    payload = dict(value)
    payload.pop("sha256", None)
    return "sha256:" + hashlib.sha256(_canonical_bytes(payload)).hexdigest()


def _reject_nonfinite(value: Any) -> None:
    if type(value) is float and not math.isfinite(value):
        raise ValueError("first-five calibration values must be finite")
    if type(value) is dict:
        for item in value.values():
            _reject_nonfinite(item)
    elif type(value) is list:
        for item in value:
            _reject_nonfinite(item)


def _rounded(value: float) -> float:
    return round(float(value), 12)


def _ratio(row: FirstFiveTrainingRow) -> float:
    assert row.first_five_runs is not None
    assert row.full_game_runs is not None
    return row.first_five_runs / row.full_game_runs


def _aggregate_share(rows: Sequence[FirstFiveTrainingRow]) -> float:
    denominator = sum(int(row.full_game_runs or 0) for row in rows)
    if denominator <= 0:
        raise FirstFiveCalibrationFitError(
            "first-five calibration has no positive full-game run denominator"
        )
    return sum(int(row.first_five_runs or 0) for row in rows) / denominator


def _quantile(values: Sequence[float], probability: float) -> float:
    ordered = sorted(values)
    if not ordered:
        raise FirstFiveCalibrationFitError("first-five calibration has no ratios")
    position = (len(ordered) - 1) * probability
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    fraction = position - lower
    return ordered[lower] * (1 - fraction) + ordered[upper] * fraction


def _game_groups(
    rows: Sequence[FirstFiveTrainingRow],
) -> tuple[tuple[FirstFiveTrainingRow, ...], ...]:
    grouped: dict[str, list[FirstFiveTrainingRow]] = defaultdict(list)
    for row in rows:
        grouped[row.game_id].append(row)
    return tuple(
        tuple(sorted(grouped[game_id], key=lambda item: item.team_id))
        for game_id in sorted(grouped)
    )


def _bootstrap_standard_error(
    rows: Sequence[FirstFiveTrainingRow],
    retained: Sequence[str],
    *,
    strength: float,
    seed: int,
) -> float:
    groups = _game_groups(rows)
    rng = random.Random(seed)
    estimates: list[float] = []
    for _ in range(BOOTSTRAP_SAMPLES):
        sample = [groups[rng.randrange(len(groups))] for _ in groups]
        flat = tuple(row for group in sample for row in group)
        global_share, adjustments = _fit_selected_model(
            flat, retained, strength=strength
        )
        estimates.append(
            _weighted_prediction_share(flat, global_share, adjustments)
        )
    mean = sum(estimates) / len(estimates)
    variance = sum((value - mean) ** 2 for value in estimates) / (
        len(estimates) - 1
    )
    return math.sqrt(max(0.0, variance))


def _temporal_folds(
    rows: Sequence[FirstFiveTrainingRow],
) -> tuple[tuple[tuple[FirstFiveTrainingRow, ...], tuple[FirstFiveTrainingRow, ...]], ...]:
    dates = sorted({row.game_date for row in rows})
    if len(dates) < 8:
        return ()
    boundaries = sorted({max(1, int(len(dates) * fraction)) for fraction in (0.4, 0.6, 0.8)})
    folds = []
    for index, boundary in enumerate(boundaries):
        next_boundary = boundaries[index + 1] if index + 1 < len(boundaries) else len(dates)
        training_dates = set(dates[:boundary])
        validation_dates = set(dates[boundary:next_boundary])
        validation = tuple(row for row in rows if row.game_date in validation_dates)
        if not validation:
            continue
        cutoff = min(row.scheduled_first_pitch for row in validation)
        training = tuple(
            row
            for row in rows
            if row.game_date in training_dates and row.label_as_of < cutoff
        )
        if not training:
            raise FirstFiveCalibrationFitError(
                "first-five calibration planned forward fold has no causal "
                "training rows; forward-fold evidence is invalid"
            )
        folds.append((training, validation))
    return tuple(folds)


def _group_adjustments(
    rows: Sequence[FirstFiveTrainingRow],
    attribute: str,
    *,
    global_share: float,
    prior_adjustments: Mapping[str, Mapping[str, float]],
    strength: float,
) -> dict[str, float]:
    observed = tuple(row for row in rows if getattr(row, attribute) is not None)
    if not observed:
        return {}
    grouped: dict[str, list[FirstFiveTrainingRow]] = defaultdict(list)
    for row in observed:
        grouped[str(getattr(row, attribute))].append(row)
    result = {}
    for key, group in sorted(grouped.items()):
        weight = len(group) / (len(group) + strength)
        denominator = sum(int(row.full_game_runs or 0) for row in group)
        if denominator <= 0:
            continue
        residual = sum(
            int(row.first_five_runs or 0)
            - _prediction(row, global_share, prior_adjustments)
            * int(row.full_game_runs or 0)
            for row in group
        ) / denominator
        result[key] = residual * weight
    return result


def _prediction(
    row: FirstFiveTrainingRow,
    global_share: float,
    adjustments: Mapping[str, Mapping[str, float]],
) -> float:
    prediction = global_share
    for attribute, values in adjustments.items():
        key = getattr(row, attribute)
        if key is not None:
            prediction += values.get(str(key), 0.0)
    return min(1.0, max(0.0, prediction))


def _fit_selected_model(
    rows: Sequence[FirstFiveTrainingRow],
    retained: Sequence[str],
    *,
    strength: float,
) -> tuple[float, dict[str, dict[str, float]]]:
    global_share = _aggregate_share(rows)
    adjustments: dict[str, dict[str, float]] = {}
    for attribute in retained:
        adjustments[attribute] = _group_adjustments(
            rows,
            attribute,
            global_share=global_share,
            prior_adjustments=adjustments,
            strength=strength,
        )
    return global_share, adjustments


def _weighted_prediction_share(
    rows: Sequence[FirstFiveTrainingRow],
    global_share: float,
    adjustments: Mapping[str, Mapping[str, float]],
) -> float:
    denominator = sum(int(row.full_game_runs or 0) for row in rows)
    if denominator <= 0:
        raise FirstFiveCalibrationFitError(
            "first-five calibration has no positive full-game run denominator"
        )
    return sum(
        _prediction(row, global_share, adjustments)
        * int(row.full_game_runs or 0)
        for row in rows
    ) / denominator


def _split_has_sample_floor(
    rows: Sequence[FirstFiveTrainingRow], attribute: str
) -> bool:
    counts: dict[str, int] = defaultdict(int)
    for row in rows:
        value = getattr(row, attribute)
        if value is not None:
            counts[str(value)] += 1
    if len(counts) < 2 or min(counts.values()) < _MINIMUM_SPLIT_LEVEL_ROWS:
        return False
    for training, _validation in _temporal_folds(rows):
        fold_counts: dict[str, int] = defaultdict(int)
        for row in training:
            value = getattr(row, attribute)
            if value is not None:
                fold_counts[str(value)] += 1
        if (
            set(fold_counts) != set(counts)
            or min(fold_counts.values()) < _MINIMUM_SPLIT_LEVEL_ROWS
        ):
            return False
    return True


def _incremental_split_evidence(
    rows: Sequence[FirstFiveTrainingRow],
    retained: Sequence[str],
    attribute: str,
    *,
    strength: float,
) -> tuple[float, float, float]:
    folds = _temporal_folds(rows)
    if not folds:
        return (0.0, 0.0, 0.0)
    gains: list[float] = []
    signs: dict[str, list[int]] = defaultdict(list)
    for training, validation in folds:
        global_share, base_adjustments = _fit_selected_model(
            training, retained, strength=strength
        )
        candidate_adjustments = _group_adjustments(
            training,
            attribute,
            global_share=global_share,
            prior_adjustments=base_adjustments,
            strength=strength,
        )
        combined = {**base_adjustments, attribute: candidate_adjustments}
        base_error = 0.0
        candidate_error = 0.0
        count = 0
        for row in validation:
            key = getattr(row, attribute)
            if key is None:
                continue
            target = _ratio(row)
            base_error += (
                target - _prediction(row, global_share, base_adjustments)
            ) ** 2
            candidate_error += (
                target - _prediction(row, global_share, combined)
            ) ** 2
            count += 1
        if count:
            gains.append((base_error - candidate_error) / count)
        for key, adjustment in candidate_adjustments.items():
            if adjustment:
                signs[key].append(1 if adjustment > 0 else -1)
    if not gains:
        return (0.0, 0.0, 0.0)
    positive_share = sum(gain > 0 for gain in gains) / len(gains)
    expected_keys = {
        str(getattr(row, attribute))
        for row in rows
        if getattr(row, attribute) is not None
    }
    stable = []
    for key in sorted(expected_keys):
        values = signs.get(key, [])
        if len(values) < 2:
            return (sum(gains) / len(gains), positive_share, 0.0)
        stable.append(max(values.count(1), values.count(-1)) / len(values))
    sign_stability = min(stable) if stable else 0.0
    return (sum(gains) / len(gains), positive_share, sign_stability)


def _select_shrinkage(
    rows: Sequence[FirstFiveTrainingRow],
) -> tuple[float, tuple[str, ...]]:
    candidates = []
    for strength in _SHRINKAGE_CANDIDATES:
        retained: list[str] = []
        remaining = list(_SPLIT_ATTRIBUTES)
        while remaining:
            eligible = []
            for attribute in remaining:
                if not _split_has_sample_floor(rows, attribute):
                    continue
                evidence = _incremental_split_evidence(
                    rows, retained, attribute, strength=strength
                )
                gain, positive_share, sign_stability = evidence
                if (
                    gain >= _MINIMUM_FORWARD_GAIN
                    and positive_share >= _MINIMUM_POSITIVE_FOLD_SHARE
                    and sign_stability >= _MINIMUM_SIGN_STABILITY
                ):
                    eligible.append((gain, -_SPLIT_ATTRIBUTES.index(attribute), attribute))
            if not eligible:
                break
            _gain, _priority, selected = max(eligible)
            retained.append(selected)
            remaining.remove(selected)
        predictions = _forward_fold_predictions(
            rows, retained, strength=strength
        )
        targets = tuple(
            _ratio(row)
            for _training, validation in _temporal_folds(rows)
            for row in validation
        )
        global_predictions = tuple(
            _aggregate_share(training)
            for training, validation in _temporal_folds(rows)
            for _row in validation
        )
        total_gain = (
            sum(
                (target - baseline) ** 2 - (target - prediction) ** 2
                for target, baseline, prediction in zip(
                    targets, global_predictions, predictions
                )
            )
            / len(targets)
            if targets
            else 0.0
        )
        candidates.append(
            (total_gain, -strength, -len(retained), tuple(retained))
        )
    _gain, negative_strength, _negative_count, retained = max(candidates)
    return (-negative_strength, retained)


def _forward_fold_predictions(
    rows: Sequence[FirstFiveTrainingRow],
    retained: Sequence[str],
    *,
    strength: float,
) -> tuple[float, ...]:
    predictions = []
    for training, validation in _temporal_folds(rows):
        global_share, adjustments = _fit_selected_model(
            training, retained, strength=strength
        )
        for row in validation:
            predictions.append(_prediction(row, global_share, adjustments))
    return tuple(predictions)


def _select_minimum_calibration_confidence(
    rows: Sequence[FirstFiveTrainingRow],
    retained: Sequence[str],
    *,
    strength: float,
) -> float:
    fold_scores = []
    for training, validation in _temporal_folds(rows):
        training_share, adjustments = _fit_selected_model(
            training, retained, strength=strength
        )
        predicted_share = _weighted_prediction_share(
            validation, training_share, adjustments
        )
        validation_share = _aggregate_share(validation)
        absolute_error = abs(predicted_share - validation_share)
        fold_scores.append(
            max(0.0, 1.0 - absolute_error / _CONFIDENCE_ERROR_SCALE)
        )
    if not fold_scores:
        raise FirstFiveCalibrationFitError(
            "first-five calibration has no forward-fold confidence evidence"
        )
    supported = tuple(
        threshold
        for threshold in _MINIMUM_CONFIDENCE_CANDIDATES
        if threshold <= min(fold_scores) + 1e-12
    )
    if not supported:
        raise FirstFiveCalibrationFitError(
            "first-five calibration forward-fold confidence is below minimum"
        )
    return max(supported)


def resolve_first_five_calibration_revision(
    revision: str,
) -> tuple[str, datetime]:
    if type(revision) is not str or not _REVISION.fullmatch(revision):
        raise FirstFiveCalibrationRevisionError(
            "implementation revision does not resolve to a Git commit"
        )
    root = Path(__file__).resolve().parents[2]
    resolved = subprocess.run(
        ["git", "rev-parse", "--verify", f"{revision}^{{commit}}"],
        cwd=root,
        text=True,
        capture_output=True,
        check=False,
    )
    full_revision = resolved.stdout.strip()
    if resolved.returncode != 0 or not _COMMIT.fullmatch(full_revision):
        raise FirstFiveCalibrationRevisionError(
            "implementation revision does not resolve to a Git commit"
        )
    timestamp = subprocess.run(
        ["git", "show", "-s", "--format=%cI", full_revision],
        cwd=root,
        text=True,
        capture_output=True,
        check=False,
    )
    try:
        created_at = datetime.fromisoformat(timestamp.stdout.strip())
    except ValueError as error:
        raise FirstFiveCalibrationRevisionError(
            "implementation revision commit timestamp is invalid"
        ) from error
    if timestamp.returncode != 0 or created_at.tzinfo is None:
        raise FirstFiveCalibrationRevisionError(
            "implementation revision commit timestamp is invalid"
        )
    return (
        full_revision,
        created_at.astimezone(timezone(timedelta(hours=9))),
    )


def calibration_builder_revision(*, require_clean: bool) -> str:
    """Return the latest committed revision of the first-five builder."""

    root = Path(__file__).resolve().parents[2]
    if require_clean:
        try:
            status = subprocess.run(
                [
                    "git",
                    "status",
                    "--porcelain",
                    "--untracked-files=all",
                    "--",
                    *CALIBRATION_BUILDER_FILES,
                ],
                cwd=root,
                text=True,
                capture_output=True,
                check=True,
            ).stdout.strip()
        except (OSError, subprocess.SubprocessError) as error:
            raise FirstFiveCalibrationRevisionError(
                "cannot inspect first-five calibration builder"
            ) from error
        if status:
            raise FirstFiveCalibrationRevisionError(
                "first-five calibration builder is dirty or uncommitted"
            )
    try:
        revision = subprocess.run(
            [
                "git",
                "log",
                "-1",
                "--format=%H",
                "--",
                *CALIBRATION_BUILDER_FILES,
            ],
            cwd=root,
            text=True,
            capture_output=True,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError) as error:
        raise FirstFiveCalibrationRevisionError(
            "cannot determine committed first-five calibration builder revision"
        ) from error
    if not _COMMIT.fullmatch(revision):
        raise FirstFiveCalibrationRevisionError(
            "cannot determine committed first-five calibration builder revision"
        )
    return revision


def fit_first_five_calibration(
    rows: Sequence[FirstFiveTrainingRow], *, revision: str, seed: int
) -> dict[str, Any]:
    if type(rows) not in (tuple, list) or any(
        type(row) is not FirstFiveTrainingRow for row in rows
    ):
        raise ValueError("rows must contain strict FirstFiveTrainingRow values")
    full_revision, created_at = resolve_first_five_calibration_revision(revision)
    if full_revision != calibration_builder_revision(require_clean=False):
        raise FirstFiveCalibrationRevisionError(
            "implementation revision must equal the current first-five calibration builder revision"
        )
    if type(seed) is not int:
        raise ValueError("seed must be an integer")
    identities: set[tuple[str, str]] = set()
    training = []
    for row in rows:
        if not INITIAL_TRAINING_WINDOW[0] <= row.game_date <= INITIAL_TRAINING_WINDOW[1]:
            continue
        if row.exclusion_reasons or not row.full_game_runs:
            continue
        identity = (row.game_id, row.team_id)
        if identity in identities:
            raise ValueError("duplicate first-five training row identity")
        identities.add(identity)
        training.append(row)
    training.sort(
        key=lambda row: (
            row.game_date,
            row.scheduled_first_pitch,
            row.game_id,
            row.team_id,
        )
    )
    eligible_games = len({row.game_id for row in training})
    if eligible_games < MINIMUM_ELIGIBLE_GAMES:
        raise FirstFiveCalibrationFitError(
            f"first-five calibration requires at least {MINIMUM_ELIGIBLE_GAMES} eligible games"
        )
    if not _temporal_folds(training):
        raise FirstFiveCalibrationFitError(
            "first-five calibration has no usable forward-fold evidence"
        )
    global_share = _aggregate_share(training)
    strength, retained = _select_shrinkage(training)
    standard_error = _bootstrap_standard_error(
        training, retained, strength=strength, seed=seed
    )
    confidence = min(
        1.0,
        math.sqrt(eligible_games / 100.0) * max(0.0, 1.0 - standard_error / 0.25),
    )
    minimum_confidence = _select_minimum_calibration_confidence(
        training, retained, strength=strength
    )
    if confidence < minimum_confidence:
        raise FirstFiveCalibrationFitError(
            "first-five calibration confidence is below its training-fitted minimum"
        )
    _share, fitted_adjustments = _fit_selected_model(
        training, retained, strength=strength
    )
    park_adjustments = fitted_adjustments.get("park_id", {})
    band_adjustments = fitted_adjustments.get("starter_entry_band", {})
    fold_predictions = _forward_fold_predictions(
        training, retained, strength=strength
    )
    if fold_predictions:
        share_min = min(global_share, _quantile(fold_predictions, 0.05))
        share_max = max(global_share, _quantile(fold_predictions, 0.95))
    else:
        share_min = share_max = global_share
    artifact: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "created_at": created_at.isoformat(),
        "training_start": INITIAL_TRAINING_WINDOW[0].isoformat(),
        "training_end": INITIAL_TRAINING_WINDOW[1].isoformat(),
        "source_sha256": sorted(
            {source for row in training for source in row.source_sha256}
        ),
        "eligible_games": eligible_games,
        "global_first_five_share": _rounded(global_share),
        "bootstrap_standard_error": _rounded(standard_error),
        "calibration_confidence": _rounded(confidence),
        "minimum_calibration_confidence": _rounded(minimum_confidence),
        "park_adjustments": {
            key: _rounded(value) for key, value in sorted(park_adjustments.items())
        },
        "starter_entry_band_adjustments": {
            key: _rounded(value) for key, value in sorted(band_adjustments.items())
        },
        "shrinkage_strength": _rounded(strength),
        "share_min": _rounded(max(0.0, share_min)),
        "share_max": _rounded(min(1.0, share_max)),
        "implementation_revision": full_revision,
    }
    artifact["sha256"] = _payload_hash(artifact)
    return artifact


def _snapshot_object(snapshot: Mapping[str, Any] | bytes) -> dict[str, Any]:
    if isinstance(snapshot, Mapping):
        return dict(snapshot)
    if type(snapshot) is not bytes:
        raise ValueError("first-five calibration snapshot must be bytes or a mapping")

    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate first-five artifact key: {key}")
            result[key] = value
        return result

    try:
        value = json.loads(
            snapshot.decode("utf-8"),
            object_pairs_hook=unique,
            parse_constant=lambda constant: (_ for _ in ()).throw(
                ValueError(f"nonfinite JSON constant: {constant}")
            ),
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError("first-five calibration snapshot is malformed") from error
    if type(value) is not dict:
        raise ValueError("first-five calibration snapshot must contain an object")
    return value


def _finite(value: Any, label: str) -> float:
    if type(value) not in (int, float) or not math.isfinite(float(value)):
        raise ValueError(f"{label} must be finite")
    return float(value)


def _probability(value: Any, label: str) -> float:
    parsed = _finite(value, label)
    if not 0 <= parsed <= 1:
        raise ValueError(f"{label} share must be between zero and one")
    return parsed


def _parse_adjustments(value: Any, label: str) -> dict[str, float]:
    if type(value) is not dict:
        raise ValueError(f"{label} adjustment map is invalid")
    parsed = {}
    for key, raw in value.items():
        if type(key) is not str or not _SPLIT_KEY.fullmatch(key):
            raise ValueError(f"{label} adjustment key is invalid")
        adjustment = _finite(raw, f"{label} adjustment")
        if not -1 <= adjustment <= 1:
            raise ValueError(f"{label} adjustment is invalid")
        parsed[key] = adjustment
    return dict(sorted(parsed.items()))


def load_first_five_calibration(
    snapshot: Mapping[str, Any] | bytes,
    *,
    scheduled_first_pitch: datetime,
    max_age_days: int,
) -> FirstFiveCalibration:
    artifact = _snapshot_object(snapshot)
    if set(artifact) != _FIELDS:
        raise ValueError("first-five calibration fields are invalid")
    _reject_nonfinite(artifact)
    if artifact["schema_version"] != SCHEMA_VERSION:
        raise ValueError("first-five calibration schema_version is invalid")
    if type(artifact["sha256"]) is not str or not _SHA256.fullmatch(
        artifact["sha256"]
    ):
        raise ValueError("first-five calibration sha256 is malformed")
    if _payload_hash(artifact) != artifact["sha256"]:
        raise ValueError("first-five calibration checksum mismatch")
    if type(scheduled_first_pitch) is not datetime or scheduled_first_pitch.tzinfo is None:
        raise ValueError("scheduled_first_pitch must be timezone-aware")
    if type(max_age_days) is not int or max_age_days < 0:
        raise ValueError("max_age_days must be a nonnegative integer")
    try:
        created_at = datetime.fromisoformat(artifact["created_at"])
        training_start = date.fromisoformat(artifact["training_start"])
        training_end = date.fromisoformat(artifact["training_end"])
    except (TypeError, ValueError) as error:
        raise ValueError("first-five calibration timestamp or date is invalid") from error
    if created_at.tzinfo is None:
        raise ValueError("first-five calibration created_at must be timezone-aware")
    age = scheduled_first_pitch - created_at
    if age < timedelta(0):
        raise ValueError("first-five calibration artifact is future-dated")
    if age > timedelta(days=max_age_days):
        raise ValueError("first-five calibration artifact is stale")
    if (training_start, training_end) != INITIAL_TRAINING_WINDOW:
        raise ValueError("first-five calibration training date boundary is invalid")
    sources = artifact["source_sha256"]
    if (
        type(sources) is not list
        or not sources
        or sources != sorted(set(sources))
        or any(type(value) is not str or not _SHA256.fullmatch(value) for value in sources)
    ):
        raise ValueError("first-five calibration source_sha256 is invalid")
    eligible_games = artifact["eligible_games"]
    if type(eligible_games) is not int or eligible_games < MINIMUM_ELIGIBLE_GAMES:
        raise ValueError("first-five calibration eligible_games is invalid")
    global_share = _probability(
        artifact["global_first_five_share"], "global_first_five_share"
    )
    standard_error = _finite(
        artifact["bootstrap_standard_error"], "bootstrap_standard_error"
    )
    if standard_error < 0:
        raise ValueError("bootstrap_standard_error must be nonnegative")
    confidence = _probability(
        artifact["calibration_confidence"], "calibration_confidence"
    )
    minimum_confidence = _probability(
        artifact["minimum_calibration_confidence"],
        "minimum_calibration_confidence",
    )
    if confidence < minimum_confidence:
        raise ValueError("first-five calibration confidence is below fitted minimum")
    shrinkage = _finite(artifact["shrinkage_strength"], "shrinkage_strength")
    if shrinkage < 0:
        raise ValueError("shrinkage_strength must be nonnegative")
    share_min = _probability(artifact["share_min"], "share_min")
    share_max = _probability(artifact["share_max"], "share_max")
    if not share_min <= global_share <= share_max:
        raise ValueError("first-five calibration share bounds are invalid")
    parks = _parse_adjustments(artifact["park_adjustments"], "park")
    bands = _parse_adjustments(
        artifact["starter_entry_band_adjustments"], "starter-entry-band"
    )
    if any(key not in {"early", *map(str, range(1, 10))} for key in bands):
        raise ValueError("starter-entry-band adjustment map is invalid")
    revision = artifact["implementation_revision"]
    if type(revision) is not str or not _COMMIT.fullmatch(revision):
        raise ValueError("first-five calibration implementation_revision is invalid")
    if revision != calibration_builder_revision(require_clean=False):
        raise FirstFiveCalibrationRevisionError(
            "first-five calibration artifact does not match the current first-five calibration builder revision"
        )
    return FirstFiveCalibration(
        SCHEMA_VERSION,
        created_at,
        training_start,
        training_end,
        tuple(sources),
        eligible_games,
        global_share,
        standard_error,
        confidence,
        minimum_confidence,
        MappingProxyType(parks),
        MappingProxyType(bands),
        shrinkage,
        share_min,
        share_max,
        revision,
        artifact["sha256"],
    )


@dataclass
class _HeldFirstFiveInput:
    label: str
    parent: RootHandle
    descriptor: int
    name: str
    sha256: str
    size: int
    device: int
    inode: int
    maximum: int
    data: bytes | None


def _input_maximum(
    label: str,
    path: Path,
    expected: VerifiedFirstFiveTrustFile | None,
) -> int:
    if label == "config":
        maximum = _MAX_CONFIG_BYTES
    elif "pointer" in label or path.name == "current":
        maximum = MAX_CALIBRATION_POINTER_BYTES
    elif path.suffix == ".parquet":
        maximum = MAX_PARQUET_FILE_BYTES
    else:
        maximum = MAX_JSON_BYTES
    if expected is not None and (
        type(expected.size) is not int
        or expected.size <= 0
        or expected.size > maximum
    ):
        raise ValueError("first-five input snapshot size is invalid")
    return maximum


def _read_bounded_input(
    descriptor: int,
    *,
    label: str,
    maximum: int,
    retain: bool,
) -> tuple[os.stat_result, str, bytes | None]:
    before = os.fstat(descriptor)
    if not stat.S_ISREG(before.st_mode):
        raise ValueError(
            f"first-five calibration {label} must be a regular file"
        )
    if before.st_nlink != 1:
        raise ValueError(
            f"first-five calibration {label} hardlink count is invalid"
        )
    if before.st_uid != os.geteuid() or before.st_mode & 0o022:
        raise ValueError(
            f"first-five calibration {label} ownership or mode is invalid"
        )
    if before.st_size <= 0 or before.st_size > maximum:
        raise ValueError(
            f"first-five calibration {label} size is outside bounded input limits"
        )
    digest = hashlib.sha256()
    retained: list[bytes] | None = [] if retain else None
    offset = 0
    while offset < before.st_size:
        chunk = os.pread(
            descriptor,
            min(_INPUT_READ_CHUNK_BYTES, before.st_size - offset),
            offset,
        )
        if not chunk:
            raise ValueError(
                f"first-five calibration {label} changed during bounded read"
            )
        offset += len(chunk)
        digest.update(chunk)
        if retained is not None:
            retained.append(chunk)
    if os.pread(descriptor, 1, before.st_size):
        raise ValueError(
            f"first-five calibration {label} changed during bounded read"
        )
    after = os.fstat(descriptor)
    if (
        (after.st_dev, after.st_ino) != (before.st_dev, before.st_ino)
        or after.st_size != before.st_size
        or after.st_mode != before.st_mode
        or after.st_uid != before.st_uid
        or after.st_nlink != before.st_nlink
    ):
        raise ValueError(
            f"first-five calibration {label} changed during bounded read"
        )
    return (
        before,
        "sha256:" + digest.hexdigest(),
        None if retained is None else b"".join(retained),
    )


class FirstFiveCalibrationOutput:
    """A fitted-artifact target pinned before any untrusted input validation."""

    def __init__(self, path: Path):
        path = Path(path)
        if not path.name or path.name in {".", ".."} or os.sep in path.name:
            raise ValueError("first-five calibration output filename is invalid")
        try:
            self.parent = open_root_handle(path.parent, create=True)
        except TrainingStoreError as error:
            raise ValueError(str(error)) from error
        self.name = path.name
        self.path = self.parent.path / self.name
        self._inputs: list[_HeldFirstFiveInput] = []
        try:
            limit = os.fpathconf(self.parent.root_fd, "PC_NAME_MAX")
            if limit >= 0 and len(os.fsencode(self.name)) > limit:
                raise ValueError(
                    "first-five calibration output filename exceeds filesystem limit"
                )
        except BaseException:
            self.close()
            raise

    def hold_inputs(self, inputs: Iterable[tuple[str, Path]]) -> None:
        for label, raw_path in inputs:
            path = Path(raw_path)
            self._hold_input(
                label,
                path,
                expected=None,
                maximum=_input_maximum(label, path, None),
                retain=False,
                required=False,
            )
        self.verify()

    def hold_input_bytes(
        self,
        label: str,
        raw_path: Path,
        *,
        required: bool = True,
    ) -> bytes | None:
        path = Path(raw_path)
        held = self._hold_input(
            label,
            path,
            expected=None,
            maximum=_input_maximum(label, path, None),
            retain=True,
            required=required,
        )
        self.verify()
        return None if held is None else held.data

    def hold_verified_inputs(
        self,
        label: str,
        consumed: tuple[VerifiedFirstFiveTrustFile, ...],
    ) -> None:
        if type(consumed) is not tuple:
            raise ValueError("first-five input snapshot file closure is invalid")
        for record in consumed:
            if type(record) is not VerifiedFirstFiveTrustFile:
                raise ValueError("first-five input snapshot file record is invalid")
            self._hold_input(
                label,
                record.path,
                expected=record,
                maximum=_input_maximum(label, record.path, record),
                retain=False,
                required=True,
            )
        self.verify()

    def hold_trust_snapshot(self, snapshot: Any) -> None:
        consumed = getattr(snapshot, "consumed_files", None)
        if type(consumed) is not tuple:
            raise ValueError("first-five trust snapshot file closure is invalid")
        self.hold_verified_inputs("park trust input", consumed)

    def _hold_input(
        self,
        label: str,
        path: Path,
        *,
        expected: VerifiedFirstFiveTrustFile | None,
        maximum: int,
        retain: bool,
        required: bool,
    ) -> _HeldFirstFiveInput | None:
        try:
            same_path = self.path.resolve(strict=False) == path.resolve(
                strict=False
            )
        except (OSError, RuntimeError) as error:
            raise ValueError(
                f"first-five calibration {label} path is invalid"
            ) from error
        if same_path:
            raise ValueError(
                f"first-five calibration output aliases {label} input"
            )
        parent: RootHandle | None = None
        descriptor: int | None = None
        try:
            parent = open_root_handle(path.parent)
            descriptor = os.open(
                path.name,
                os.O_RDONLY
                | getattr(os, "O_CLOEXEC", 0)
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_NONBLOCK", 0),
                dir_fd=parent.root_fd,
            )
            opened = os.fstat(descriptor)
            if not stat.S_ISREG(opened.st_mode):
                raise ValueError(
                    f"first-five calibration {label} must be a regular file"
                )
            try:
                output = os.stat(
                    self.name,
                    dir_fd=self.parent.root_fd,
                    follow_symlinks=False,
                )
            except FileNotFoundError:
                output = None
            if output is not None and (
                output.st_dev,
                output.st_ino,
            ) == (opened.st_dev, opened.st_ino):
                raise ValueError(
                    f"first-five calibration output aliases {label} input"
                )
            opened, digest, data = _read_bounded_input(
                descriptor,
                label=label,
                maximum=maximum,
                retain=retain,
            )
            if expected is not None and (
                expected.path != path
                or expected.sha256 != digest
                or expected.size != opened.st_size
                or (expected.device, expected.inode)
                != (opened.st_dev, opened.st_ino)
            ):
                raise ValueError(
                    "first-five trust snapshot input identity or digest changed"
                )
            verify_entry(parent.root_fd, path.name, descriptor)
            parent.verify()
            held = _HeldFirstFiveInput(
                label=label,
                parent=parent,
                descriptor=descriptor,
                name=path.name,
                sha256=digest,
                size=opened.st_size,
                device=opened.st_dev,
                inode=opened.st_ino,
                maximum=maximum,
                data=data,
            )
            self._inputs.append(held)
            parent = None
            descriptor = None
            return held
        except FileNotFoundError as error:
            if required or expected is not None:
                raise ValueError(
                    f"first-five calibration {label} input is missing"
                ) from error
            return None
        except (OSError, TrainingStoreError) as error:
            raise ValueError(
                f"first-five calibration {label} identity cannot be verified"
            ) from error
        finally:
            if descriptor is not None:
                os.close(descriptor)
            if parent is not None:
                parent.close()

    def verify(self) -> None:
        try:
            self.parent.verify()
            for held in self._inputs:
                held.parent.verify()
                opened = os.fstat(held.descriptor)
                current = os.stat(
                    held.name,
                    dir_fd=held.parent.root_fd,
                    follow_symlinks=False,
                )
                if (
                    not stat.S_ISREG(current.st_mode)
                    or (current.st_dev, current.st_ino)
                    != (held.device, held.inode)
                    or (opened.st_dev, opened.st_ino)
                    != (held.device, held.inode)
                    or current.st_size != held.size
                ):
                    raise ValueError(
                        f"first-five calibration {held.label} changed during secured operation"
                    )
                _, digest, _ = _read_bounded_input(
                    held.descriptor,
                    label=held.label,
                    maximum=held.maximum,
                    retain=False,
                )
                if digest != held.sha256:
                    raise ValueError(
                        f"first-five calibration {held.label} digest changed during secured operation"
                    )
                reopened = open_regular_at(
                    held.parent.root_fd, held.name,
                )
                try:
                    reopened_info = os.fstat(reopened)
                    if (
                        (reopened_info.st_dev, reopened_info.st_ino)
                        != (held.device, held.inode)
                        or reopened_info.st_size != held.size
                    ):
                        raise ValueError(
                            f"first-five calibration {held.label} digest changed during secured operation"
                        )
                    _, reopened_digest, _ = _read_bounded_input(
                        reopened,
                        label=held.label,
                        maximum=held.maximum,
                        retain=False,
                    )
                    if reopened_digest != held.sha256:
                        raise ValueError(
                            f"first-five calibration {held.label} digest changed during secured operation"
                        )
                    verify_entry(held.parent.root_fd, held.name, reopened)
                finally:
                    os.close(reopened)
        except (FileNotFoundError, TrainingStoreError) as error:
            raise ValueError(str(error)) from error

    def write(self, artifact: Mapping[str, Any]) -> None:
        encoded = _canonical_bytes(artifact) + b"\n"
        digest = hashlib.sha256(os.fsencode(self.name)).hexdigest()[:24]
        temporary = (
            f".first-five-tmp-{digest}-{os.getpid():x}-{time.time_ns():x}"
        )
        try:
            self.verify()
            descriptor = open_regular_at(
                self.parent.root_fd,
                temporary,
                write=True,
                create_exclusive=True,
            )
            try:
                offset = 0
                while offset < len(encoded):
                    written = os.write(descriptor, encoded[offset:])
                    if written <= 0:
                        raise OSError("short write for first-five calibration output")
                    offset += written
                os.fsync(descriptor)
                verify_entry(self.parent.root_fd, temporary, descriptor)
            finally:
                os.close(descriptor)
            self.verify()
            os.replace(
                temporary,
                self.name,
                src_dir_fd=self.parent.root_fd,
                dst_dir_fd=self.parent.root_fd,
            )
            os.fsync(self.parent.root_fd)
            published = open_regular_at(self.parent.root_fd, self.name)
            try:
                if read_descriptor(published, max(len(encoded), 1)) != encoded:
                    raise ValueError(
                        "first-five calibration publication content mismatch"
                    )
                verify_entry(self.parent.root_fd, self.name, published)
            finally:
                os.close(published)
            self.verify()
        except TrainingStoreError as error:
            raise ValueError(str(error)) from error
        finally:
            try:
                os.unlink(temporary, dir_fd=self.parent.root_fd)
            except FileNotFoundError:
                pass

    def close(self) -> None:
        for held in reversed(self._inputs):
            try:
                os.close(held.descriptor)
            finally:
                held.parent.close()
        self._inputs = []
        parent = getattr(self, "parent", None)
        if parent is not None:
            parent.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.close()


def open_first_five_calibration_output(path: Path) -> FirstFiveCalibrationOutput:
    return FirstFiveCalibrationOutput(path)


def write_first_five_calibration(path: Path, artifact: Mapping[str, Any]) -> None:
    """Atomically replace only the explicitly requested fitted output."""
    with open_first_five_calibration_output(path) as target:
        target.write(artifact)


__all__ = [
    "BOOTSTRAP_SAMPLES",
    "CALIBRATION_BUILDER_FILES",
    "FirstFiveCalibration",
    "FirstFiveCalibrationOutput",
    "FirstFiveCalibrationFitError",
    "FirstFiveCalibrationRevisionError",
    "calibration_builder_revision",
    "fit_first_five_calibration",
    "load_first_five_calibration",
    "open_first_five_calibration_output",
    "resolve_first_five_calibration_revision",
    "write_first_five_calibration",
]
