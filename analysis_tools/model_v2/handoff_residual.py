"""Source-backed evidence for the starter-to-bullpen handoff cluster."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import hashlib
import json
import math
from pathlib import Path
import subprocess
from types import MappingProxyType
from typing import Any

from .bullpen import BULLPEN_TIERS, normalize_reliever_role


HANDOFF_SOURCE_SCHEMA = "bullpen-handoff-source.v1"
HANDOFF_RESIDUAL_SCHEMA = "bullpen-handoff-residual.v1"
FROZEN_TRAINING_LEAGUE_IR_SCORE_RATE = 0.30
MINIMUM_HANDOFF_TRAINING_ROWS = 8
INITIAL_HANDOFF_TRAINING_WINDOW = (date(2024, 3, 1), date(2025, 12, 31))
_KST_OFFSET = timedelta(hours=9)
_MAX_BULLPEN_COUNT = 1_000_000
_SHRINKAGE_CANDIDATES = (4.0, 8.0, 16.0, 32.0)
_TAIL_QUANTILE_CANDIDATES = (0.70, 0.80, 0.90)
_EXPECTED_FORWARD_FOLD_COUNT = 3
_MAX_ELIGIBLE_ROWS = 10_000
_MAX_ARTIFACT_AGE_DAYS = 36_500
_MAX_TRAINING_BRIDGE_RUNS = 100.0
_MAX_RAW_HANDOFF_RESIDUAL_ABS = _MAX_TRAINING_BRIDGE_RUNS
_MIN_HANDOFF_EXPOSURE = (15.0 - 14.0) / 6.0
_MAX_UNIT_HANDOFF_RESIDUAL_ABS = (
    _MAX_RAW_HANDOFF_RESIDUAL_ABS / _MIN_HANDOFF_EXPOSURE
)
_MAX_HANDOFF_BRIDGE_INPUT_RUNS = 30.0
_MAX_HANDOFF_EXPOSURE = 1.5
_MAX_HANDOFF_EXISTING_SIGMA = 1.0
_MAX_HANDOFF_LOGNORMAL_RATE = 1_000_000.0
_STABLE_RANDOM_UNIFORM_FLOOR = 2.0**-53
_STABLE_NORMAL_ABS_MAX = math.sqrt(
    -2.0 * math.log(_STABLE_RANDOM_UNIFORM_FLOOR)
)
_MAX_HANDOFF_BRIDGE_MEAN = (
    2.0 * _MAX_HANDOFF_BRIDGE_INPUT_RUNS * _MAX_HANDOFF_EXPOSURE
)
_SAFE_HANDOFF_TOTAL_SIGMA = _STABLE_NORMAL_ABS_MAX - math.sqrt(
    _STABLE_NORMAL_ABS_MAX**2
    - 2.0 * math.log(_MAX_HANDOFF_LOGNORMAL_RATE / _MAX_HANDOFF_BRIDGE_MEAN)
)
# At mean 90 and every StableRandom normal draw, this floor stays below 1e6.
_MAX_HANDOFF_SIGMA_DELTA = math.floor(
    ((_SAFE_HANDOFF_TOTAL_SIGMA - _MAX_HANDOFF_EXISTING_SIGMA)
     / _MAX_HANDOFF_EXPOSURE)
    * 100.0
) / 100.0
# Artifact seeds use the complete unsigned 64-bit range.
_MAX_SEED = (1 << 64) - 1
_COMMIT_LENGTH = 40
_SHA256_LENGTH = 71
_TARGET_DEFINITION = "official_bridge_runs_minus_existing_bridge_mean_same_exposure"
_PARAMETER_SCALE = "per_unit_handoff_exposure"
CALIBRATION_BUILDER_FILES = (
    "analysis_tools/model_v2/calibration_data.py",
    "analysis_tools/model_v2/cli.py",
    "analysis_tools/model_v2/handoff_residual.py",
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
_RESIDUAL_PARAMETER_FIELDS = (
    "residual_mean_delta_runs",
    "residual_sigma_delta",
    "residual_upper_tail_probability",
    "residual_cluster_increment_runs",
)
HANDOFF_RUNTIME_PARAMETER_LIMITS = MappingProxyType(
    {
        "residual_mean_delta_runs": (
            -_MAX_HANDOFF_BRIDGE_INPUT_RUNS,
            _MAX_HANDOFF_BRIDGE_INPUT_RUNS,
        ),
        "residual_sigma_delta": (0.0, _MAX_HANDOFF_SIGMA_DELTA),
        "residual_upper_tail_probability": (0.0, 1.0),
        "residual_cluster_increment_runs": (
            0.0,
            _MAX_HANDOFF_BRIDGE_INPUT_RUNS,
        ),
    }
)
_ARTIFACT_FIELDS = frozenset(
    {
        "schema_version",
        "created_at",
        "training_start",
        "training_end",
        "source_sha256",
        "eligible_rows",
        "forward_fold_count",
        "target_definition",
        "training_residual_mean_runs",
        "parameter_scale",
        "feature_names",
        "shrinkage_strength",
        "tail_quantile",
        *_RESIDUAL_PARAMETER_FIELDS,
        "fitted_bounds",
        "implementation_revision",
        "seed",
        "sha256",
    }
)
_SOURCE_FIELDS = frozenset({"schema_version", "team_id", "as_of", "relievers"})
_RELIEVER_FIELDS = frozenset(
    {
        "player_id",
        "role",
        "tier",
        "component_quality",
        "availability_probability",
        "average_entry_inning",
        "recent_appearances",
        "season_inherited_runners",
        "season_inherited_runners_scored",
        "inherited_runner_fields_observed",
    }
)
_APPEARANCE_FIELDS = frozenset(
    {
        "days_ago",
        "pitches",
        "entered_with_runners",
        "inherited_runners_scored",
    }
)
_LEGACY_ROLE_TIER_ALIASES = {
    "A": "closer",
    "B": "trusted_bridge",
    "C": "middle",
    "D": "low_leverage",
    "core": "closer",
    "bridge": "trusted_bridge",
    "middle": "middle",
    "low": "low_leverage",
}
_SOURCE_ROLE_TIERS = {
    "closer": "A",
    "fireman": "A",
    "high_leverage": "A",
    "primary_setup": "A",
    "setup": "A",
    "trusted_bridge": "B",
    "middle": "C",
    "long": "C",
    "bulk": "C",
    "conditional": "C",
    "mop_up": "D",
    "low_leverage": "D",
}


class HandoffEvidenceError(ValueError):
    """Raised when handoff evidence cannot be compiled safely."""


class HandoffResidualFitError(ValueError):
    """Raised when the training-only handoff cohort cannot support a fit."""


class HandoffResidualRevisionError(HandoffResidualFitError):
    """Raised when fitted lineage does not name the current builder revision."""


@dataclass(frozen=True)
class HandoffResidualArtifact:
    schema_version: str
    created_at: datetime
    training_start: date
    training_end: date
    source_sha256: tuple[str, ...]
    eligible_rows: int
    forward_fold_count: int
    target_definition: str
    training_residual_mean_runs: float
    parameter_scale: str
    feature_names: tuple[str, ...]
    shrinkage_strength: float
    tail_quantile: float
    residual_mean_delta_runs: float
    residual_sigma_delta: float
    residual_upper_tail_probability: float
    residual_cluster_increment_runs: float
    fitted_bounds: Mapping[str, Mapping[str, float]]
    implementation_revision: str
    seed: int
    sha256: str

    def runtime_values(self, safety_caps: Any) -> dict[str, float]:
        """Apply only the narrower intersection of fitted and YAML bounds."""

        caps = _safety_caps(safety_caps)
        yaml_bounds = {
            "residual_mean_delta_runs": (
                caps["handoff_residual_mean_min"],
                caps["handoff_residual_mean_max"],
            ),
            "residual_sigma_delta": (0.0, caps["handoff_residual_sigma_max"]),
            "residual_upper_tail_probability": (
                0.0,
                caps["handoff_upper_tail_probability_max"],
            ),
            "residual_cluster_increment_runs": (
                0.0,
                caps["handoff_cluster_increment_runs_max"],
            ),
        }
        result = {}
        for name in _RESIDUAL_PARAMETER_FIELDS:
            fitted = self.fitted_bounds[name]
            lower = max(float(fitted["lower"]), yaml_bounds[name][0])
            upper = min(float(fitted["upper"]), yaml_bounds[name][1])
            if lower > upper:
                raise ValueError(f"{name} fitted and YAML bounds do not intersect")
            result[name] = min(upper, max(lower, float(getattr(self, name))))
        return result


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
        raise ValueError(f"handoff residual artifact is not canonical JSON: {error}") from error


def _artifact_hash(value: Mapping[str, Any]) -> str:
    payload = dict(value)
    payload.pop("sha256", None)
    return "sha256:" + hashlib.sha256(_canonical_bytes(payload)).hexdigest()


def _rounded(value: float) -> float:
    return round(float(value), 12)


def _quantile(values: Sequence[float], probability: float) -> float:
    ordered = sorted(float(value) for value in values)
    if not ordered:
        raise HandoffResidualFitError("handoff residual fit has no values")
    position = (len(ordered) - 1) * probability
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    fraction = position - lower
    return ordered[lower] * (1.0 - fraction) + ordered[upper] * fraction


def _temporal_folds(
    rows: Sequence[Any],
) -> tuple[tuple[tuple[Any, ...], tuple[Any, ...]], ...]:
    dates = sorted({row.game_date for row in rows})
    if len(dates) < 8:
        return ()
    boundaries = sorted(
        {max(1, int(len(dates) * fraction)) for fraction in (0.4, 0.6, 0.8)}
    )
    folds = []
    for index, boundary in enumerate(boundaries):
        next_boundary = (
            boundaries[index + 1] if index + 1 < len(boundaries) else len(dates)
        )
        training_dates = set(dates[:boundary])
        validation_dates = set(dates[boundary:next_boundary])
        validation = tuple(row for row in rows if row.game_date in validation_dates)
        if not validation:
            continue
        validation_cutoff = min(row.scheduled_first_pitch for row in validation)
        training = tuple(
            row
            for row in rows
            if row.game_date in training_dates
            and row.label_as_of < validation_cutoff
        )
        if training and validation:
            folds.append((training, validation))
    return tuple(folds)


def _fit_number(value: Any, label: str) -> float:
    if type(value) not in (int, float):
        raise HandoffResidualFitError(f"{label} must be finite")
    try:
        parsed = float(value)
    except (OverflowError, TypeError, ValueError) as error:
        raise HandoffResidualFitError(f"{label} must be finite") from error
    if not math.isfinite(parsed) or not 0.0 <= parsed <= _MAX_TRAINING_BRIDGE_RUNS:
        raise HandoffResidualFitError(
            f"{label} must be between zero and {_MAX_TRAINING_BRIDGE_RUNS}"
        )
    return parsed


def _target(row: Any) -> float:
    if row.official_bridge_runs is None or row.base_bridge_expected_runs is None:
        raise HandoffResidualFitError("eligible handoff row is missing its residual target")
    official = _fit_number(row.official_bridge_runs, "official_bridge_runs")
    base = _fit_number(
        row.base_bridge_expected_runs, "base_bridge_expected_runs"
    )
    return official - base


def _handoff_exposure(row: Any) -> float:
    outs = row.starter_outs
    if type(outs) is not int or not 0 <= outs < 15:
        raise HandoffResidualFitError(
            "eligible handoff row requires starter_outs between zero and fourteen"
        )
    exposure = max(0.0, min(1.5, (15.0 - outs) / 6.0))
    if exposure <= 0.0:
        raise HandoffResidualFitError("eligible handoff row has no handoff exposure")
    return exposure


def _unit_target(row: Any) -> float:
    value = _target(row) / _handoff_exposure(row)
    if not (
        -_MAX_UNIT_HANDOFF_RESIDUAL_ABS
        <= value
        <= _MAX_UNIT_HANDOFF_RESIDUAL_ABS
    ):
        raise HandoffResidualFitError(
            "unit handoff residual exceeds its theoretical training domain"
        )
    return value


def _bound_runtime_parameter(name: str, value: float) -> float:
    lower, upper = HANDOFF_RUNTIME_PARAMETER_LIMITS[name]
    return min(upper, max(lower, float(value)))


def _fit_terms(
    targets: Sequence[float], *, strength: float, tail_quantile: float
) -> dict[str, float]:
    count = len(targets)
    if count == 0:
        raise HandoffResidualFitError("handoff residual fit has no targets")
    mean = sum(targets) / (count + strength)
    variance = sum((value - mean) ** 2 for value in targets) / (count + strength)
    sigma = math.sqrt(max(0.0, variance))
    threshold = _quantile(targets, tail_quantile)
    upper = [value for value in targets if value > threshold]
    probability = len(upper) / (count + strength)
    increment = sum(max(0.0, value - mean) for value in upper) / (
        len(upper) + strength
    )
    result = {
        "residual_mean_delta_runs": mean,
        "residual_sigma_delta": sigma,
        "residual_upper_tail_probability": probability,
        "residual_cluster_increment_runs": increment,
        "tail_threshold": threshold,
    }
    for name in _RESIDUAL_PARAMETER_FIELDS:
        result[name] = _bound_runtime_parameter(name, result[name])
    return result


def _candidate_loss(
    folds: Sequence[
        tuple[tuple[Any, ...], tuple[Any, ...]]
    ],
    *,
    strength: float,
    tail_quantile: float,
) -> float:
    losses = []
    for training, validation in folds:
        fitted = _fit_terms(
            tuple(_unit_target(row) for row in training),
            strength=strength,
            tail_quantile=tail_quantile,
        )
        threshold = fitted["tail_threshold"]
        probability = fitted["residual_upper_tail_probability"]
        increment = fitted["residual_cluster_increment_runs"]
        mean = fitted["residual_mean_delta_runs"]
        for row in validation:
            exposure = _handoff_exposure(row)
            value = _target(row)
            predicted_mean = mean * exposure
            predicted_probability = probability * min(1.0, exposure)
            predicted_increment = increment * exposure
            squared_error = (value - predicted_mean) ** 2
            tail = 1.0 if value > threshold * exposure else 0.0
            brier = (tail - predicted_probability) ** 2
            excess_error = (
                abs(
                    max(0.0, value - predicted_mean) - predicted_increment
                )
                if tail
                else 0.0
            )
            losses.append(squared_error + 0.10 * brier + 0.05 * excess_error)
    if not losses:
        raise HandoffResidualFitError(
            "handoff residual fit has no forward temporal validation evidence"
        )
    return sum(losses) / len(losses)


def _select_fit_contract(
    folds: Sequence[
        tuple[tuple[Any, ...], tuple[Any, ...]]
    ],
) -> tuple[float, float]:
    candidates = []
    for strength in _SHRINKAGE_CANDIDATES:
        for tail_quantile in _TAIL_QUANTILE_CANDIDATES:
            candidates.append(
                (
                    _candidate_loss(
                        folds,
                        strength=strength,
                        tail_quantile=tail_quantile,
                    ),
                    strength,
                    tail_quantile,
                )
            )
    _, strength, tail_quantile = min(candidates)
    return strength, tail_quantile


def _forward_fit_bounds(
    folds: Sequence[
        tuple[tuple[Any, ...], tuple[Any, ...]]
    ],
    final: Mapping[str, float],
    *,
    strength: float,
    tail_quantile: float,
) -> dict[str, dict[str, float]]:
    estimates = [
        _fit_terms(
            tuple(_unit_target(row) for row in training),
            strength=strength,
            tail_quantile=tail_quantile,
        )
        for training, _validation in folds
    ]
    result = {}
    for name in _RESIDUAL_PARAMETER_FIELDS:
        values = [estimate[name] for estimate in estimates]
        values.append(float(final[name]))
        lower = min(float(final[name]), _quantile(values, 0.05))
        upper = max(float(final[name]), _quantile(values, 0.95))
        if name != "residual_mean_delta_runs":
            lower = max(0.0, lower)
        lower = _bound_runtime_parameter(name, lower)
        upper = _bound_runtime_parameter(name, upper)
        result[name] = {"lower": _rounded(lower), "upper": _rounded(upper)}
    return result


def calibration_builder_revision(*, require_clean: bool) -> str:
    """Return the latest committed revision of the calibration builder allowlist."""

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
            raise HandoffResidualRevisionError(
                "cannot inspect calibration builder implementation"
            ) from error
        if status:
            raise HandoffResidualRevisionError(
                "calibration builder implementation is dirty or uncommitted"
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
        raise HandoffResidualRevisionError(
            "cannot determine committed calibration builder revision"
        ) from error
    if (
        len(revision) != _COMMIT_LENGTH
        or any(character not in "0123456789abcdef" for character in revision)
    ):
        raise HandoffResidualRevisionError(
            "cannot determine committed calibration builder revision"
        )
    return revision


def fit_handoff_residual(
    rows: Sequence[Any], *, revision: str, seed: int
) -> dict[str, Any]:
    """Fit a deterministic training-only residual distribution."""

    from .calibration_data import HandoffTrainingRow
    from .first_five_calibration import resolve_first_five_calibration_revision

    if type(rows) not in (tuple, list) or any(
        type(row) is not HandoffTrainingRow for row in rows
    ):
        raise ValueError("rows must contain strict HandoffTrainingRow values")
    full_revision, created_at = resolve_first_five_calibration_revision(revision)
    current_revision = calibration_builder_revision(require_clean=False)
    if full_revision != current_revision:
        raise HandoffResidualRevisionError(
            "implementation revision must equal the current calibration builder revision"
        )
    if type(seed) is not int or not 0 <= seed <= _MAX_SEED:
        raise ValueError("seed must be an unsigned 64-bit integer")
    identities = set()
    training = []
    for row in rows:
        if not INITIAL_HANDOFF_TRAINING_WINDOW[0] <= row.game_date <= INITIAL_HANDOFF_TRAINING_WINDOW[1]:
            continue
        if row.exclusion_reasons or row.starter_outs is None or row.starter_outs >= 15:
            continue
        identity = (row.game_id, row.pitching_team_id)
        if identity in identities:
            raise ValueError("duplicate handoff residual training row identity")
        identities.add(identity)
        training.append(row)
    training.sort(
        key=lambda row: (
            row.game_date,
            row.scheduled_first_pitch,
            row.game_id,
            row.pitching_team_id,
        )
    )
    if len(training) < MINIMUM_HANDOFF_TRAINING_ROWS:
        raise HandoffResidualFitError(
            f"handoff residual fit requires at least {MINIMUM_HANDOFF_TRAINING_ROWS} eligible rows"
        )
    folds = _temporal_folds(training)
    if len(folds) != _EXPECTED_FORWARD_FOLD_COUNT:
        raise HandoffResidualFitError(
            f"handoff residual fit requires {_EXPECTED_FORWARD_FOLD_COUNT} forward temporal folds"
        )
    if len(training) > _MAX_ELIGIBLE_ROWS:
        raise HandoffResidualFitError("handoff residual fit exceeds the row safety limit")
    strength, tail_quantile = _select_fit_contract(folds)
    raw_targets = tuple(_target(row) for row in training)
    unit_targets = tuple(_unit_target(row) for row in training)
    fitted = _fit_terms(
        unit_targets, strength=strength, tail_quantile=tail_quantile
    )
    artifact: dict[str, Any] = {
        "schema_version": HANDOFF_RESIDUAL_SCHEMA,
        "created_at": created_at.isoformat(),
        "training_start": INITIAL_HANDOFF_TRAINING_WINDOW[0].isoformat(),
        "training_end": INITIAL_HANDOFF_TRAINING_WINDOW[1].isoformat(),
        "source_sha256": sorted(
            {source for row in training for source in row.source_sha256}
        ),
        "eligible_rows": len(training),
        "forward_fold_count": len(folds),
        "target_definition": _TARGET_DEFINITION,
        "training_residual_mean_runs": _rounded(
            sum(raw_targets) / len(raw_targets)
        ),
        "parameter_scale": _PARAMETER_SCALE,
        "feature_names": [],
        "shrinkage_strength": _rounded(strength),
        "tail_quantile": _rounded(tail_quantile),
        **{name: _rounded(fitted[name]) for name in _RESIDUAL_PARAMETER_FIELDS},
        "fitted_bounds": _forward_fit_bounds(
            folds,
            fitted,
            strength=strength,
            tail_quantile=tail_quantile,
        ),
        "implementation_revision": full_revision,
        "seed": seed,
    }
    artifact["sha256"] = _artifact_hash(artifact)
    return artifact


def _snapshot_object(snapshot: Mapping[str, Any] | bytes) -> dict[str, Any]:
    if isinstance(snapshot, Mapping):
        return dict(snapshot)
    if type(snapshot) is not bytes:
        raise ValueError("handoff residual snapshot must be bytes or a mapping")

    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate handoff residual artifact key: {key}")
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
        raise ValueError("handoff residual snapshot is malformed") from error
    if type(value) is not dict:
        raise ValueError("handoff residual snapshot must contain an object")
    return value


def _artifact_number(value: Any, label: str) -> float:
    if type(value) not in (int, float):
        raise ValueError(f"{label} must be finite")
    try:
        parsed = float(value)
    except (OverflowError, TypeError, ValueError) as error:
        raise ValueError(f"{label} must be finite") from error
    if not math.isfinite(parsed):
        raise ValueError(f"{label} must be finite")
    return parsed


def _parse_bounds(value: Any) -> dict[str, Mapping[str, float]]:
    if type(value) is not dict or set(value) != set(_RESIDUAL_PARAMETER_FIELDS):
        raise ValueError("handoff residual fitted_bounds fields are invalid")
    result = {}
    for name in _RESIDUAL_PARAMETER_FIELDS:
        raw = value[name]
        if type(raw) is not dict or set(raw) != {"lower", "upper"}:
            raise ValueError(f"{name} fitted bounds are invalid")
        lower = _artifact_number(raw["lower"], f"{name}.lower")
        upper = _artifact_number(raw["upper"], f"{name}.upper")
        domain_lower, domain_upper = HANDOFF_RUNTIME_PARAMETER_LIMITS[name]
        if (
            lower > upper
            or not domain_lower <= lower <= domain_upper
            or not domain_lower <= upper <= domain_upper
        ):
            raise ValueError(f"{name} fitted bounds are invalid")
        result[name] = MappingProxyType({"lower": lower, "upper": upper})
    return result


def _residual_parameter(value: Any, name: str) -> float:
    parsed = _artifact_number(value, name)
    lower, upper = HANDOFF_RUNTIME_PARAMETER_LIMITS[name]
    if not lower <= parsed <= upper:
        raise ValueError(f"{name} is outside its realizable domain")
    return parsed


def _reject_nonfinite(value: Any) -> None:
    if type(value) is float and not math.isfinite(value):
        raise ValueError("handoff residual artifact values must be finite")
    if type(value) is dict:
        for item in value.values():
            _reject_nonfinite(item)
    elif type(value) is list:
        for item in value:
            _reject_nonfinite(item)


def load_handoff_residual(
    snapshot: Mapping[str, Any] | bytes,
    *,
    scheduled_first_pitch: datetime,
    max_age_days: int,
) -> HandoffResidualArtifact:
    artifact = _snapshot_object(snapshot)
    if set(artifact) != _ARTIFACT_FIELDS:
        raise ValueError("handoff residual artifact fields are invalid")
    _reject_nonfinite(artifact)
    if artifact["schema_version"] != HANDOFF_RESIDUAL_SCHEMA:
        raise ValueError("handoff residual schema_version is invalid")
    sha256 = artifact["sha256"]
    if not _valid_sha256(sha256):
        raise ValueError("handoff residual sha256 is malformed")
    if _artifact_hash(artifact) != sha256:
        raise ValueError("handoff residual checksum mismatch")
    if type(scheduled_first_pitch) is not datetime or scheduled_first_pitch.tzinfo is None:
        raise ValueError("scheduled_first_pitch must be timezone-aware")
    if (
        type(max_age_days) is not int
        or not 0 <= max_age_days <= _MAX_ARTIFACT_AGE_DAYS
    ):
        raise ValueError(
            f"max_age_days must be between zero and {_MAX_ARTIFACT_AGE_DAYS}"
        )
    try:
        created_at = datetime.fromisoformat(artifact["created_at"])
        training_start = date.fromisoformat(artifact["training_start"])
        training_end = date.fromisoformat(artifact["training_end"])
    except (TypeError, ValueError) as error:
        raise ValueError("handoff residual timestamp or date is invalid") from error
    if created_at.tzinfo is None:
        raise ValueError("handoff residual created_at must be timezone-aware")
    try:
        age = scheduled_first_pitch - created_at
        maximum_age = timedelta(days=max_age_days)
    except (OverflowError, TypeError, ValueError) as error:
        raise ValueError("handoff residual artifact age is invalid") from error
    if age < timedelta(0):
        raise ValueError("handoff residual artifact is future-dated")
    if age > maximum_age:
        raise ValueError("handoff residual artifact is stale")
    if (training_start, training_end) != INITIAL_HANDOFF_TRAINING_WINDOW:
        raise ValueError("handoff residual training boundary is invalid")
    sources = artifact["source_sha256"]
    if (
        type(sources) is not list
        or not sources
        or sources != sorted(set(sources))
        or any(not _valid_sha256(value) for value in sources)
    ):
        raise ValueError("handoff residual source_sha256 is invalid")
    eligible_rows = artifact["eligible_rows"]
    folds = artifact["forward_fold_count"]
    if (
        type(eligible_rows) is not int
        or not MINIMUM_HANDOFF_TRAINING_ROWS
        <= eligible_rows
        <= _MAX_ELIGIBLE_ROWS
    ):
        raise ValueError("handoff residual eligible_rows is invalid")
    if type(folds) is not int or folds != _EXPECTED_FORWARD_FOLD_COUNT:
        raise ValueError("handoff residual forward_fold_count is invalid")
    if artifact["target_definition"] != _TARGET_DEFINITION:
        raise ValueError("handoff residual target_definition is invalid")
    if artifact["parameter_scale"] != _PARAMETER_SCALE:
        raise ValueError("handoff residual parameter_scale is invalid")
    features = artifact["feature_names"]
    if features != []:
        raise ValueError("handoff residual feature_names must be empty")
    shrinkage = _artifact_number(artifact["shrinkage_strength"], "shrinkage_strength")
    tail_quantile = _artifact_number(artifact["tail_quantile"], "tail_quantile")
    if (
        shrinkage not in _SHRINKAGE_CANDIDATES
        or tail_quantile not in _TAIL_QUANTILE_CANDIDATES
    ):
        raise ValueError("handoff residual fitted selection is invalid")
    training_mean = _artifact_number(
        artifact["training_residual_mean_runs"], "training_residual_mean_runs"
    )
    if not (
        -_MAX_RAW_HANDOFF_RESIDUAL_ABS
        <= training_mean
        <= _MAX_RAW_HANDOFF_RESIDUAL_ABS
    ):
        raise ValueError(
            "training_residual_mean_runs is outside its realizable domain"
        )
    bounds = _parse_bounds(artifact["fitted_bounds"])
    parameters = {}
    for name in _RESIDUAL_PARAMETER_FIELDS:
        value = _residual_parameter(artifact[name], name)
        if not bounds[name]["lower"] <= value <= bounds[name]["upper"]:
            raise ValueError(f"{name} falls outside fitted bounds")
        parameters[name] = value
    revision = artifact["implementation_revision"]
    if (
        type(revision) is not str
        or len(revision) != _COMMIT_LENGTH
        or any(character not in "0123456789abcdef" for character in revision)
    ):
        raise ValueError("handoff residual implementation_revision is invalid")
    if revision != calibration_builder_revision(require_clean=False):
        raise HandoffResidualRevisionError(
            "handoff residual artifact does not match the current handoff residual builder revision"
        )
    seed = artifact["seed"]
    if type(seed) is not int or not 0 <= seed <= _MAX_SEED:
        raise ValueError("handoff residual seed is invalid")
    return HandoffResidualArtifact(
        HANDOFF_RESIDUAL_SCHEMA,
        created_at,
        training_start,
        training_end,
        tuple(sources),
        eligible_rows,
        folds,
        _TARGET_DEFINITION,
        training_mean,
        _PARAMETER_SCALE,
        tuple(features),
        shrinkage,
        tail_quantile,
        parameters["residual_mean_delta_runs"],
        parameters["residual_sigma_delta"],
        parameters["residual_upper_tail_probability"],
        parameters["residual_cluster_increment_runs"],
        MappingProxyType(bounds),
        revision,
        seed,
        sha256,
    )


def _valid_sha256(value: Any) -> bool:
    return (
        type(value) is str
        and len(value) == _SHA256_LENGTH
        and value.startswith("sha256:")
        and all(character in "0123456789abcdef" for character in value[7:])
    )


def _safety_caps(value: Any) -> dict[str, float]:
    names = {
        "handoff_residual_mean_min",
        "handoff_residual_mean_max",
        "handoff_residual_sigma_max",
        "handoff_upper_tail_probability_max",
        "handoff_cluster_increment_runs_max",
    }
    raw = (
        dict(value)
        if isinstance(value, Mapping)
        else {name: getattr(value, name, None) for name in names}
    )
    if set(raw) != names:
        raise ValueError("handoff residual YAML safety caps are invalid")
    result = {name: _artifact_number(raw[name], name) for name in names}
    if result["handoff_residual_mean_min"] > result["handoff_residual_mean_max"]:
        raise ValueError("handoff residual YAML mean bounds are invalid")
    if any(
        result[name] < 0.0
        for name in (
            "handoff_residual_sigma_max",
            "handoff_upper_tail_probability_max",
            "handoff_cluster_increment_runs_max",
        )
    ) or result["handoff_upper_tail_probability_max"] > 1.0:
        raise ValueError("handoff residual YAML safety caps are invalid")
    return result


def open_handoff_residual_output(path: Any) -> Any:
    """Reuse the pinned and atomic fitted-output implementation."""

    from .first_five_calibration import FirstFiveCalibrationOutput

    return FirstFiveCalibrationOutput(path)


def compile_handoff_evidence(
    starter: Any, bullpen_source: Any, priors: Any
) -> dict[str, Any]:
    """Compile evidence only; Task 6 remains responsible for residual fitting."""

    expected_outs = _number(_value(starter, "expected_outs"), "expected_outs")
    if not 0.0 <= expected_outs <= 27.0:
        raise HandoffEvidenceError("expected_outs must be between 0 and 27")
    inning = _handoff_inning(expected_outs)
    if not isinstance(bullpen_source, Mapping):
        raise HandoffEvidenceError("bullpen handoff source must be a mapping")
    has_source_schema = "schema_version" in bullpen_source
    source_schema = bullpen_source.get("schema_version")
    first_pitch_raw = _value(starter, "scheduled_first_pitch")
    first_pitch = (
        None
        if first_pitch_raw is None
        else _kst_datetime(first_pitch_raw, "scheduled_first_pitch")
    )
    league_rate = _prior_rate(
        priors,
        "league_inherited_runner_score_rate",
        FROZEN_TRAINING_LEAGUE_IR_SCORE_RATE,
    )
    prior_strength = _positive_prior(
        priors, "inherited_runner_prior_strength", 10.0
    )
    prior_availability = _prior_rate(
        priors, "prior_candidate_availability", 0.65
    )
    prior_quality = _prior_rate(priors, "prior_candidate_quality", 0.50)

    if not has_source_schema:
        _validate_legacy_source(bullpen_source)
        return _prior_only_cluster(
            inning,
            first_pitch,
            league_rate,
            prior_availability,
            prior_quality,
        )
    if source_schema != HANDOFF_SOURCE_SCHEMA:
        raise HandoffEvidenceError("bullpen handoff source schema_version is invalid")
    if first_pitch is None:
        raise HandoffEvidenceError(
            "scheduled_first_pitch is required for source-backed handoff evidence"
        )

    expected_team_id = _text(_value(starter, "team_id"), "starter team_id")
    normalized_source = _normalize_source(bullpen_source, first_pitch)
    if normalized_source["team_id"] != expected_team_id:
        raise HandoffEvidenceError(
            "starter team_id must match bullpen handoff source team_id"
        )
    tier_mixture = _tier_mixture(priors, inning["tier_mixture_inning"])
    candidates = [
        _candidate(row, first_pitch, league_rate, prior_strength)
        for row in normalized_source["relievers"]
        if row["availability_probability"] > 0.0
    ]
    candidates.sort(
        key=lambda row: (
            -tier_mixture[row["tier"]],
            abs(row["average_entry_inning"] - inning["projected_handoff_inning"]),
            -(row["availability_probability"] * row["component_quality"]),
            row["player_id"],
        )
    )
    selected = candidates[:2]
    pair = list(selected)
    while len(pair) < 2:
        pair.append(
            _prior_candidate(league_rate, prior_availability, prior_quality)
        )

    quality_values = [
        row["availability_probability"] * row["component_quality"] for row in pair
    ]
    candidate_rates = [float(row["shrunk_inherited_runner_rate"]) for row in pair]
    observed_candidates = [row for row in selected if row["inherited_runner_fields_observed"]]
    inherited_sample = sum(
        int(row["recent_entered_with_runners"] or 0) for row in observed_candidates
    )
    total_quality = sum(quality_values)
    if all(rate == candidate_rates[0] for rate in candidate_rates[1:]):
        inherited_rate = candidate_rates[0]
    elif total_quality > 0.0:
        inherited_rate = sum(
            rate * quality for rate, quality in zip(candidate_rates, quality_values)
        ) / total_quality
    else:
        inherited_rate = sum(candidate_rates) / len(candidate_rates)
    candidate_prior_sources = {
        str(row["inherited_runner_prior_source"]) for row in pair
    }
    prior_source = (
        "training_league"
        if candidate_prior_sources == {"training_league"}
        else "candidate_pair_shrunk"
    )

    confidence = 0.80 if len(selected) == 2 else 0.50 if len(selected) == 1 else 0.20
    if len(observed_candidates) < len(selected):
        confidence *= 0.80
    evidence = {
        **inning,
        "team_id": normalized_source["team_id"],
        "window_as_of": first_pitch.isoformat(),
        "source_as_of": normalized_source["as_of"].isoformat(),
        "season_role_quality_as_of": normalized_source["as_of"].isoformat(),
        "workload_window": _window(first_pitch, 3),
        "inherited_runner_window": _window(first_pitch, 30),
        "eligible_bridge_relief_count": len(candidates),
        "eligible_player_ids": [row["player_id"] for row in candidates],
        "candidate_pair": pair,
        "replacement_quality_drop": max(0.0, quality_values[0] - quality_values[1]),
        "inherited_runner_sample": inherited_sample,
        "inherited_runner_fields_observed": bool(observed_candidates),
        "inherited_runner_rate": inherited_rate,
        "inherited_runner_prior_source": prior_source,
    }
    return _cluster("source_backed", confidence, evidence)


def _validate_legacy_source(source: Mapping[str, Any]) -> None:
    _text(source.get("team_id"), "legacy bullpen handoff source team_id")
    raw_relievers = source.get("relievers")
    if not isinstance(raw_relievers, Sequence) or isinstance(
        raw_relievers, (str, bytes, bytearray)
    ):
        raise HandoffEvidenceError(
            "legacy bullpen handoff relievers must be a sequence"
        )
    if not raw_relievers:
        raise HandoffEvidenceError(
            "legacy bullpen handoff relievers must be non-empty"
        )
    if len(raw_relievers) > 100:
        raise HandoffEvidenceError("legacy bullpen handoff relievers exceed safe limit")
    player_ids = []
    for row in raw_relievers:
        if not isinstance(row, Mapping):
            raise HandoffEvidenceError(
                "legacy bullpen handoff reliever must be a mapping"
            )
        player_id = _text(
            row.get("player_id"), "legacy bullpen handoff reliever player_id"
        )
        player_ids.append(player_id)
        tier_role = None
        raw_tier = row.get("role_tier")
        if raw_tier is not None:
            if type(raw_tier) is not str or not raw_tier.strip():
                raise HandoffEvidenceError(
                    f"legacy bullpen handoff reliever {player_id} role_tier is invalid"
                )
            tier_key = raw_tier.strip()
            tier_role = _LEGACY_ROLE_TIER_ALIASES.get(
                tier_key.upper(), _LEGACY_ROLE_TIER_ALIASES.get(tier_key.lower())
            )
            if tier_role is None:
                raise HandoffEvidenceError(
                    f"legacy bullpen handoff reliever {player_id} role_tier is invalid"
                )
        role = row.get("role")
        if role is None:
            role = tier_role
        if type(role) is not str or not role.strip():
            raise HandoffEvidenceError(
                f"legacy bullpen handoff reliever {player_id} role evidence is required"
            )
        try:
            normalize_reliever_role(role)
        except ValueError as error:
            raise HandoffEvidenceError(
                f"legacy bullpen handoff reliever {player_id} role is invalid"
            ) from error
    if len(player_ids) != len(set(player_ids)):
        raise HandoffEvidenceError(
            "legacy bullpen handoff player_id values must be unique"
        )


def _normalize_source(source: Mapping[str, Any], first_pitch: datetime) -> dict[str, Any]:
    _closed_fields(source, _SOURCE_FIELDS, "bullpen handoff source")
    team_id = _text(source.get("team_id"), "team_id")
    as_of = _kst_datetime(source.get("as_of"), "bullpen handoff source as_of")
    if as_of >= first_pitch:
        raise HandoffEvidenceError("bullpen handoff source as_of must be before first pitch")
    raw_relievers = source.get("relievers")
    if not isinstance(raw_relievers, Sequence) or isinstance(
        raw_relievers, (str, bytes, bytearray)
    ):
        raise HandoffEvidenceError("bullpen handoff relievers must be a sequence")
    if len(raw_relievers) > 100:
        raise HandoffEvidenceError("bullpen handoff relievers exceed safe limit")
    relievers = [_normalize_reliever(row) for row in raw_relievers]
    for reliever in relievers:
        for appearance in reliever["recent_appearances"]:
            try:
                appearance_date = first_pitch.date() - timedelta(
                    days=appearance["days_ago"]
                )
            except OverflowError as error:
                raise HandoffEvidenceError(
                    "recent appearance days_ago exceeds supported date range"
                ) from error
            if appearance_date >= as_of.date():
                raise HandoffEvidenceError(
                    "recent appearance date must be before source as_of date"
                )
    player_ids = [row["player_id"] for row in relievers]
    if len(player_ids) != len(set(player_ids)):
        raise HandoffEvidenceError("bullpen handoff player_id values must be unique")
    return {"team_id": team_id, "as_of": as_of, "relievers": relievers}


def _normalize_reliever(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise HandoffEvidenceError("bullpen handoff reliever must be a mapping")
    _closed_fields(raw, _RELIEVER_FIELDS, "bullpen handoff reliever")
    player_id = _text(raw.get("player_id"), "player_id")
    role = _text(raw.get("role"), f"reliever {player_id} role")
    try:
        canonical_role = normalize_reliever_role(role)
    except ValueError as error:
        raise HandoffEvidenceError(f"reliever {player_id} role is invalid") from error
    if canonical_role != role:
        raise HandoffEvidenceError(f"reliever {player_id} role must be canonical")
    tier = _text(raw.get("tier"), f"reliever {player_id} tier")
    if tier not in BULLPEN_TIERS:
        raise HandoffEvidenceError(f"reliever {player_id} tier is invalid")
    if tier != _SOURCE_ROLE_TIERS[canonical_role]:
        raise HandoffEvidenceError(
            f"reliever {player_id} role and tier are inconsistent"
        )
    quality = _rate(raw.get("component_quality"), f"reliever {player_id} component_quality")
    availability = _rate(
        raw.get("availability_probability"),
        f"reliever {player_id} availability_probability",
    )
    entry = _number(raw.get("average_entry_inning"), f"reliever {player_id} average_entry_inning")
    if not 1.0 <= entry <= 9.0:
        raise HandoffEvidenceError(
            f"reliever {player_id} average_entry_inning must be between 1 and 9"
        )
    observed = raw.get("inherited_runner_fields_observed")
    if type(observed) is not bool:
        raise HandoffEvidenceError(
            f"reliever {player_id} inherited_runner_fields_observed must be boolean"
        )
    recent_raw = raw.get("recent_appearances")
    if not isinstance(recent_raw, Sequence) or isinstance(
        recent_raw, (str, bytes, bytearray)
    ):
        raise HandoffEvidenceError(
            f"reliever {player_id} recent_appearances must be a sequence"
        )
    if len(recent_raw) > 100:
        raise HandoffEvidenceError("recent_appearances exceed safe limit")
    recent = [_normalize_appearance(row, player_id, observed) for row in recent_raw]
    if observed:
        season_inherited = _count(
            raw.get("season_inherited_runners"),
            f"reliever {player_id} season_inherited_runners",
        )
        season_scored = _count(
            raw.get("season_inherited_runners_scored"),
            f"reliever {player_id} season_inherited_runners_scored",
        )
        if season_scored > season_inherited:
            raise HandoffEvidenceError("season inherited runners scored cannot exceed inherited runners")
        recent_inherited = sum(
            row["entered_with_runners"] for row in recent if row["days_ago"] <= 30
        )
        recent_scored = sum(
            row["inherited_runners_scored"] for row in recent if row["days_ago"] <= 30
        )
        if recent_inherited > season_inherited or recent_scored > season_scored:
            raise HandoffEvidenceError("recent inherited-runner counts cannot exceed season counts")
    else:
        season_inherited = raw.get("season_inherited_runners")
        season_scored = raw.get("season_inherited_runners_scored")
        if season_inherited is not None or season_scored is not None:
            raise HandoffEvidenceError("unobserved season inherited-runner fields must be null")
    return {
        "player_id": player_id,
        "role": canonical_role,
        "tier": tier,
        "component_quality": quality,
        "availability_probability": availability,
        "average_entry_inning": entry,
        "recent_appearances": recent,
        "season_inherited_runners": season_inherited,
        "season_inherited_runners_scored": season_scored,
        "inherited_runner_fields_observed": observed,
    }


def _normalize_appearance(raw: Any, player_id: str, observed: bool) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise HandoffEvidenceError("recent appearance must be a mapping")
    _closed_fields(raw, _APPEARANCE_FIELDS, "recent appearance")
    days_ago = _count(raw.get("days_ago"), f"reliever {player_id} days_ago")
    if days_ago < 1:
        raise HandoffEvidenceError("recent appearance days_ago must be at least 1")
    pitches = _count(raw.get("pitches"), f"reliever {player_id} pitches")
    if observed:
        entered = _count(
            raw.get("entered_with_runners"),
            f"reliever {player_id} entered_with_runners",
        )
        scored = _count(
            raw.get("inherited_runners_scored"),
            f"reliever {player_id} inherited_runners_scored",
        )
        if scored > entered:
            raise HandoffEvidenceError("inherited runners scored cannot exceed entered with runners")
    else:
        entered = raw.get("entered_with_runners")
        scored = raw.get("inherited_runners_scored")
        if entered is not None or scored is not None:
            raise HandoffEvidenceError("unobserved recent inherited-runner fields must be null")
    return {
        "days_ago": days_ago,
        "pitches": pitches,
        "entered_with_runners": entered,
        "inherited_runners_scored": scored,
    }


def _candidate(
    row: Mapping[str, Any],
    first_pitch: datetime,
    league_rate: float,
    prior_strength: float,
) -> dict[str, Any]:
    workload = [item for item in row["recent_appearances"] if item["days_ago"] <= 3]
    recent = [item for item in row["recent_appearances"] if item["days_ago"] <= 30]
    observed = bool(row["inherited_runner_fields_observed"])
    if observed:
        recent_entered = sum(item["entered_with_runners"] for item in recent)
        recent_scored = sum(item["inherited_runners_scored"] for item in recent)
        season_inherited = int(row["season_inherited_runners"])
        season_scored = int(row["season_inherited_runners_scored"])
        if season_inherited > 0:
            prior_rate = season_scored / season_inherited
            prior_source = "season_to_date"
        else:
            prior_rate = league_rate
            prior_source = "training_league_no_season_exposure"
        shrunk = (recent_scored + prior_strength * prior_rate) / (
            recent_entered + prior_strength
        )
    else:
        recent_entered = None
        recent_scored = None
        season_inherited = None
        season_scored = None
        prior_rate = league_rate
        prior_source = "training_league"
        shrunk = league_rate
    return {
        "player_id": row["player_id"],
        "role": row["role"],
        "tier": row["tier"],
        "component_quality": row["component_quality"],
        "availability_probability": row["availability_probability"],
        "average_entry_inning": row["average_entry_inning"],
        "workload_pitches_previous_3_days": sum(item["pitches"] for item in workload),
        "inherited_runner_appearances_previous_30_days": len(recent),
        "recent_entered_with_runners": recent_entered,
        "recent_inherited_runners_scored": recent_scored,
        "season_inherited_runners": season_inherited,
        "season_inherited_runners_scored": season_scored,
        "inherited_runner_fields_observed": observed,
        "inherited_runner_prior_source": prior_source,
        "shrunk_inherited_runner_rate": shrunk,
        "window_as_of": first_pitch.isoformat(),
        "prior_only": False,
    }


def _prior_candidate(rate: float, availability: float, quality: float) -> dict[str, Any]:
    return {
        "player_id": None,
        "role": None,
        "tier": None,
        "component_quality": quality,
        "availability_probability": availability,
        "average_entry_inning": None,
        "workload_pitches_previous_3_days": 0,
        "inherited_runner_appearances_previous_30_days": 0,
        "recent_entered_with_runners": None,
        "recent_inherited_runners_scored": None,
        "season_inherited_runners": None,
        "season_inherited_runners_scored": None,
        "inherited_runner_fields_observed": False,
        "inherited_runner_prior_source": "training_league",
        "shrunk_inherited_runner_rate": rate,
        "window_as_of": None,
        "prior_only": True,
    }


def _prior_only_cluster(
    inning: Mapping[str, Any],
    first_pitch: datetime | None,
    rate: float,
    availability: float,
    quality: float,
) -> dict[str, Any]:
    pair = [
        _prior_candidate(rate, availability, quality),
        _prior_candidate(rate, availability, quality),
    ]
    evidence = {
        **inning,
        "window_as_of": None if first_pitch is None else first_pitch.isoformat(),
        "source_as_of": None,
        "season_role_quality_as_of": None,
        "workload_window": None if first_pitch is None else _window(first_pitch, 3),
        "inherited_runner_window": None if first_pitch is None else _window(first_pitch, 30),
        "eligible_bridge_relief_count": 0,
        "eligible_player_ids": [],
        "candidate_pair": pair,
        "replacement_quality_drop": 0.0,
        "inherited_runner_sample": 0,
        "inherited_runner_fields_observed": False,
        "inherited_runner_rate": rate,
        "inherited_runner_prior_source": "training_league",
    }
    return _cluster("prior_only", 0.0, evidence)


def _cluster(status: str, confidence: float, evidence: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "status": status,
        "residual_mean_delta_runs": 0.0,
        "residual_sigma_delta": 0.0,
        "residual_upper_tail_probability": 0.0,
        "residual_cluster_increment_runs": 0.0,
        "confidence": confidence,
        "evidence": dict(evidence),
    }


def _handoff_inning(expected_outs: float) -> dict[str, Any]:
    completed = math.floor(expected_outs / 3.0)
    projected = max(1, min(9, completed + 1))
    recorded = expected_outs - 3.0 * completed
    remaining = 0.0 if expected_outs >= 27.0 else 3.0 - recorded
    mixture_inning = max(5, min(9, projected))
    return {
        "completed_innings": completed,
        "projected_handoff_inning": projected,
        "expected_outs_remaining": remaining,
        "tier_mixture_inning": mixture_inning,
        "early_entry": projected < 5,
    }


def _tier_mixture(priors: Any, inning: int) -> dict[str, float]:
    raw = _value(priors, "tier_appearance_probability")
    if raw is None:
        raw = _value(priors, "role_mixture")
    if not isinstance(raw, Mapping):
        raise HandoffEvidenceError("tier_appearance_probability prior is required")
    values = raw.get(inning, raw.get(str(inning)))
    if not isinstance(values, Mapping) or set(values) != set(BULLPEN_TIERS):
        raise HandoffEvidenceError("tier appearance mixture must contain tiers A-D")
    return {tier: _rate(values[tier], f"tier {tier} appearance probability") for tier in BULLPEN_TIERS}


def _window(first_pitch: datetime, days: int) -> dict[str, str]:
    end = first_pitch.date() - timedelta(days=1)
    start = first_pitch.date() - timedelta(days=days)
    return {"start": start.isoformat(), "end": end.isoformat(), "as_of": first_pitch.isoformat()}


def _closed_fields(value: Mapping[str, Any], expected: frozenset[str], label: str) -> None:
    actual = set(value)
    unknown = sorted(
        actual - expected,
        key=lambda item: (type(item).__name__, repr(item)),
    )
    missing = sorted(expected - actual)
    if unknown:
        fields = ", ".join(repr(item) for item in unknown)
        raise HandoffEvidenceError(f"{label} has unknown fields: {fields}")
    if missing:
        raise HandoffEvidenceError(f"{label} is missing fields: {', '.join(missing)}")


def _value(value: Any, name: str) -> Any:
    if isinstance(value, Mapping):
        return value.get(name)
    return getattr(value, name, None)


def _text(value: Any, label: str) -> str:
    if type(value) is not str or not value or value.strip() != value:
        raise HandoffEvidenceError(f"{label} must be non-empty canonical text")
    return value


def _number(value: Any, label: str) -> float:
    if type(value) not in (int, float):
        raise HandoffEvidenceError(f"{label} must be finite")
    try:
        result = float(value)
    except (OverflowError, TypeError, ValueError) as error:
        raise HandoffEvidenceError(f"{label} must be finite") from error
    if not math.isfinite(result):
        raise HandoffEvidenceError(f"{label} must be finite")
    return result


def _rate(value: Any, label: str) -> float:
    result = _number(value, label)
    if not 0.0 <= result <= 1.0:
        raise HandoffEvidenceError(f"{label} must be between 0 and 1")
    return result


def _count(value: Any, label: str) -> int:
    if type(value) is not int or not 0 <= value <= _MAX_BULLPEN_COUNT:
        raise HandoffEvidenceError(
            f"{label} must be an integer between 0 and {_MAX_BULLPEN_COUNT}"
        )
    return value


def _prior_rate(priors: Any, name: str, default: float) -> float:
    value = _value(priors, name)
    return _rate(default if value is None else value, name)


def _positive_prior(priors: Any, name: str, default: float) -> float:
    value = _value(priors, name)
    result = _number(default if value is None else value, name)
    if result <= 0:
        raise HandoffEvidenceError(f"{name} must be positive")
    return result


def _kst_datetime(value: Any, label: str) -> datetime:
    if isinstance(value, datetime):
        result = value
    elif type(value) is str:
        try:
            result = datetime.fromisoformat(value)
        except ValueError as error:
            raise HandoffEvidenceError(f"{label} must be an ISO datetime") from error
    else:
        raise HandoffEvidenceError(f"{label} must be an ISO datetime")
    if result.utcoffset() != _KST_OFFSET:
        raise HandoffEvidenceError(f"{label} must use KST +09:00")
    return result


__all__ = [
    "HANDOFF_RUNTIME_PARAMETER_LIMITS",
    "HANDOFF_RESIDUAL_SCHEMA",
    "HANDOFF_SOURCE_SCHEMA",
    "HandoffEvidenceError",
    "HandoffResidualArtifact",
    "HandoffResidualFitError",
    "HandoffResidualRevisionError",
    "calibration_builder_revision",
    "compile_handoff_evidence",
    "fit_handoff_residual",
    "load_handoff_residual",
    "open_handoff_residual_output",
]
