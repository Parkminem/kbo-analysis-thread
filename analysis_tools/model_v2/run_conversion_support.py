"""Training-only run-conversion support and its market-facing evidence gate."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import hashlib
import json
import math
from pathlib import Path
import random
import subprocess
from types import MappingProxyType
from typing import Any, Sequence

from .training_data import (
    RUN_CONVERSION_MAX_COUNT,
    RUN_CONVERSION_MINIMUM_TRAINING_ROWS,
    RUN_CONVERSION_MINIMUM_VISUAL_PLAYERS,
)


RUN_CONVERSION_SUPPORT_SCHEMA = "run-conversion-support.v1"
RUN_CONVERSION_GATE_SCHEMA = "run-conversion-gate.v2"
RUN_CONVERSION_UNAVAILABLE_REASON = (
    "run_conversion_support_artifact_unavailable"
)
RUN_CONVERSION_COMPONENTS = (
    "traffic_lift",
    "damage_lift",
    "conversion_lift",
    "top_six_extra_base_hit_density",
    "top_six_adjacency",
    "ground_ball_double_play_exposure",
    "runner_advancement",
)
RUN_CONVERSION_COMPONENT_DIRECTIONS = MappingProxyType({
    "traffic_lift": 1,
    "damage_lift": 1,
    "conversion_lift": 1,
    "top_six_extra_base_hit_density": 1,
    "top_six_adjacency": 1,
    "ground_ball_double_play_exposure": -1,
    "runner_advancement": 1,
})
# Live compilation has no trustworthy pregame runner-advancement source yet.
_RUNTIME_UNAVAILABLE_COMPONENTS = frozenset({"runner_advancement"})
VISUAL_ACTIVATION_COMPONENTS = (
    "traffic_lift",
    "damage_lift",
    "conversion_lift",
)
RUN_CONVERSION_CONFIDENCE_FEATURES = (
    *RUN_CONVERSION_COMPONENTS,
    "visual_coverage",
    "effective_plate_appearances",
)
RUN_CONVERSION_MODEL_NEUTRAL_PRIORS = MappingProxyType({
    "traffic_lift": 0.0,
    "damage_lift": 0.0,
    "conversion_lift": 0.0,
    "top_six_adjacency": 0.0,
    # 0.70 * league GDP + 0.20 * CS + 0.10 * runner-out defaults.
    "ground_ball_double_play_exposure": 0.0445,
    "runner_advancement": 0.0,
})
AGGREGATION_POLICY = MappingProxyType(
    {
        "full_game_side": "selected_team",
        "full_game_handicap": "displayed_selected_team",
        "first_five_handicap": "displayed_selected_team",
        "full_game_total_over": "any_active_team_supported",
        "first_five_total_over": "any_active_team_supported",
        "total_under": "not_applicable",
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
        "feature_names",
        "component_weights",
        "confidence_weights",
        "opportunity_scales",
        "activation_threshold",
        "support_threshold",
        "minimum_confidence",
        "implementation_revision",
        "seed",
        "sha256",
    }
)
_SIDE_EVIDENCE_FIELDS = frozenset({"components", "coverage"})
_NUMERIC_COMPONENT_FIELDS = frozenset(
    {"value", "opportunities", "prior", "observed", "eligible"}
)
_ADJACENCY_FIELDS = frozenset(
    {
        "connected_pairs",
        "lineup_break_count",
        "opportunities",
        "prior",
        "observed",
        "eligible",
    }
)
_COVERAGE_FIELDS = frozenset(
    {"visual_players", "lineup_size", "effective_plate_appearances"}
)
_EFFECTIVE_PA_FULL_CONFIDENCE = 100
_SHA256_PREFIX_LENGTH = 71
_TARGET_DEFINITION = "realized_run_conversion_above_pregame_baseline"
_INITIAL_TRAINING_WINDOW = (date(2024, 3, 1), date(2025, 12, 31))
_EXPECTED_FORWARD_FOLDS = 3
_MAX_TRAINING_PAIRS = 10_000
_KST_OFFSET = timedelta(hours=9)
CALIBRATION_BUILDER_FILES = (
    "analysis_tools/model_v2/calibration_data.py",
    "analysis_tools/model_v2/cli.py",
    "analysis_tools/model_v2/run_conversion_support.py",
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


class RunConversionSupportError(ValueError):
    """Raised when run-conversion evidence or an artifact is invalid."""


class RunConversionSupportFitError(RunConversionSupportError):
    """Raised when the frozen training cohort cannot support a fit."""


class RunConversionSupportRevisionError(RunConversionSupportFitError):
    """Raised when fitted lineage does not name the current builder."""


@dataclass(frozen=True)
class RunConversionSupportArtifact:
    schema_version: str
    created_at: datetime
    training_start: date
    training_end: date
    source_sha256: tuple[str, ...]
    eligible_rows: int
    forward_fold_count: int
    target_definition: str
    feature_names: tuple[str, ...]
    component_weights: Mapping[str, float]
    confidence_weights: Mapping[str, float]
    opportunity_scales: Mapping[str, float]
    activation_threshold: float
    support_threshold: float
    minimum_confidence: float
    implementation_revision: str
    seed: int
    sha256: str

    def as_mapping(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "created_at": self.created_at.isoformat(),
            "training_start": self.training_start.isoformat(),
            "training_end": self.training_end.isoformat(),
            "source_sha256": list(self.source_sha256),
            "eligible_rows": self.eligible_rows,
            "forward_fold_count": self.forward_fold_count,
            "target_definition": self.target_definition,
            "feature_names": list(self.feature_names),
            "component_weights": dict(self.component_weights),
            "confidence_weights": dict(self.confidence_weights),
            "opportunity_scales": dict(self.opportunity_scales),
            "activation_threshold": self.activation_threshold,
            "support_threshold": self.support_threshold,
            "minimum_confidence": self.minimum_confidence,
            "implementation_revision": self.implementation_revision,
            "seed": self.seed,
            "sha256": self.sha256,
        }


def _canonical_bytes(value: Mapping[str, Any]) -> bytes:
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    except (OverflowError, TypeError, ValueError) as error:
        raise RunConversionSupportError(
            "run-conversion value is not canonical JSON"
        ) from error


def _artifact_hash(value: Mapping[str, Any]) -> str:
    payload = dict(value)
    payload.pop("sha256", None)
    return "sha256:" + hashlib.sha256(_canonical_bytes(payload)).hexdigest()


def _is_sha256(value: Any) -> bool:
    return (
        type(value) is str
        and len(value) == _SHA256_PREFIX_LENGTH
        and value.startswith("sha256:")
        and all(character in "0123456789abcdef" for character in value[7:])
    )


def _number(value: Any, label: str, *, minimum: float, maximum: float) -> float:
    if type(value) not in (int, float):
        raise RunConversionSupportError(f"{label} must be a finite number")
    try:
        parsed = float(value)
    except (OverflowError, TypeError, ValueError) as error:
        raise RunConversionSupportError(f"{label} must be a finite number") from error
    if not math.isfinite(parsed) or not minimum <= parsed <= maximum:
        raise RunConversionSupportError(f"{label} is outside its valid range")
    return parsed


def _count(
    value: Any,
    label: str,
    *,
    maximum: int = RUN_CONVERSION_MAX_COUNT,
) -> int:
    if type(value) is not int or not 0 <= value <= maximum:
        raise RunConversionSupportError(
            f"{label} must be a bounded nonnegative integer"
        )
    return value


def _validate_artifact_mapping(value: Any) -> dict[str, Any]:
    if type(value) is not dict or set(value) != _ARTIFACT_FIELDS:
        raise RunConversionSupportError(
            "run-conversion support artifact fields are invalid"
        )
    artifact = deepcopy(value)
    if artifact["schema_version"] != RUN_CONVERSION_SUPPORT_SCHEMA:
        raise RunConversionSupportError(
            "run-conversion support artifact schema_version is invalid"
        )
    if not _is_sha256(artifact["sha256"]):
        raise RunConversionSupportError(
            "run-conversion support artifact sha256 is invalid"
        )
    if _artifact_hash(artifact) != artifact["sha256"]:
        raise RunConversionSupportError(
            "run-conversion support artifact checksum mismatch"
        )
    if artifact["target_definition"] != _TARGET_DEFINITION:
        raise RunConversionSupportError(
            "run-conversion support target_definition is invalid"
        )
    if artifact["feature_names"] != list(RUN_CONVERSION_COMPONENTS):
        raise RunConversionSupportError(
            "run-conversion support feature_names are invalid"
        )
    sources = artifact["source_sha256"]
    if (
        type(sources) is not list
        or not sources
        or sources != sorted(set(sources))
        or any(not _is_sha256(item) for item in sources)
    ):
        raise RunConversionSupportError(
            "run-conversion support source_sha256 is invalid"
        )
    _count(artifact["eligible_rows"], "eligible_rows")
    if not RUN_CONVERSION_MINIMUM_TRAINING_ROWS <= artifact["eligible_rows"] <= _MAX_TRAINING_PAIRS:
        raise RunConversionSupportError("eligible_rows is outside its fitted range")
    if (
        type(artifact["forward_fold_count"]) is not int
        or artifact["forward_fold_count"] != 3
    ):
        raise RunConversionSupportError("forward_fold_count must be three")
    revision = artifact["implementation_revision"]
    if (
        type(revision) is not str
        or len(revision) != 40
        or any(character not in "0123456789abcdef" for character in revision)
    ):
        raise RunConversionSupportError(
            "implementation_revision must be a full Git SHA"
        )
    _count(artifact["seed"], "seed", maximum=(1 << 64) - 1)

    component_weights = artifact["component_weights"]
    if type(component_weights) is not dict or set(component_weights) != set(
        RUN_CONVERSION_COMPONENTS
    ):
        raise RunConversionSupportError("component_weights fields are invalid")
    parsed_component_weights = {
        name: _number(
            component_weights[name],
            f"component_weights.{name}",
            minimum=-1.0,
            maximum=1.0,
        )
        for name in RUN_CONVERSION_COMPONENTS
    }
    if not math.isclose(
        math.fsum(abs(value) for value in parsed_component_weights.values()),
        1.0,
        rel_tol=0.0,
        abs_tol=1e-9,
    ):
        raise RunConversionSupportError("component_weights must have unit L1 norm")
    if any(
        weight * RUN_CONVERSION_COMPONENT_DIRECTIONS[name] < 0.0
        for name, weight in parsed_component_weights.items()
    ):
        raise RunConversionSupportError("component_weights violate direction contract")
    if parsed_component_weights["runner_advancement"] != 0.0:
        raise RunConversionSupportError(
            "component_weights.runner_advancement must be zero"
        )

    confidence_weights = artifact["confidence_weights"]
    if type(confidence_weights) is not dict or set(confidence_weights) != set(
        RUN_CONVERSION_CONFIDENCE_FEATURES
    ):
        raise RunConversionSupportError("confidence_weights fields are invalid")
    parsed_confidence_weights = {
        name: _number(
            confidence_weights[name],
            f"confidence_weights.{name}",
            minimum=0.0,
            maximum=1.0,
        )
        for name in RUN_CONVERSION_CONFIDENCE_FEATURES
    }
    if not math.isclose(
        math.fsum(parsed_confidence_weights.values()),
        1.0,
        rel_tol=0.0,
        abs_tol=1e-9,
    ):
        raise RunConversionSupportError("confidence_weights must sum to one")
    if parsed_confidence_weights["runner_advancement"] != 0.0:
        raise RunConversionSupportError(
            "confidence_weights.runner_advancement must be zero"
        )

    opportunity_scales = artifact["opportunity_scales"]
    if type(opportunity_scales) is not dict or set(opportunity_scales) != set(
        RUN_CONVERSION_CONFIDENCE_FEATURES
    ):
        raise RunConversionSupportError("opportunity_scales fields are invalid")
    parsed_opportunity_scales = {
        name: _number(
            opportunity_scales[name],
            f"opportunity_scales.{name}",
            minimum=1.0,
            maximum=float(RUN_CONVERSION_MAX_COUNT),
        )
        for name in RUN_CONVERSION_CONFIDENCE_FEATURES
    }

    artifact["component_weights"] = parsed_component_weights
    artifact["confidence_weights"] = parsed_confidence_weights
    artifact["opportunity_scales"] = parsed_opportunity_scales
    artifact["activation_threshold"] = _number(
        artifact["activation_threshold"],
        "activation_threshold",
        minimum=0.0,
        maximum=1.0,
    )
    if artifact["activation_threshold"] <= 0.0:
        raise RunConversionSupportError(
            "activation_threshold must be strictly positive"
        )
    artifact["support_threshold"] = _number(
        artifact["support_threshold"],
        "support_threshold",
        minimum=-2.0,
        maximum=2.0,
    )
    artifact["minimum_confidence"] = _number(
        artifact["minimum_confidence"],
        "minimum_confidence",
        minimum=0.0,
        maximum=1.0,
    )
    try:
        created_at = datetime.fromisoformat(artifact["created_at"])
        training_start = date.fromisoformat(artifact["training_start"])
        training_end = date.fromisoformat(artifact["training_end"])
    except (TypeError, ValueError) as error:
        raise RunConversionSupportError(
            "run-conversion support timestamp or date is invalid"
        ) from error
    if created_at.tzinfo is None or created_at.utcoffset() != _KST_OFFSET:
        raise RunConversionSupportError(
            "run-conversion support created_at must be timezone-aware KST"
        )
    if (training_start, training_end) != _INITIAL_TRAINING_WINDOW:
        raise RunConversionSupportError(
            "run-conversion support training boundary is invalid"
        )
    return artifact


def calibration_builder_revision(*, require_clean: bool) -> str:
    """Return the latest committed revision of this calibration builder."""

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
            raise RunConversionSupportRevisionError(
                "cannot inspect run-conversion calibration builder"
            ) from error
        if status:
            raise RunConversionSupportRevisionError(
                "run-conversion calibration builder is dirty or uncommitted"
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
        raise RunConversionSupportRevisionError(
            "cannot determine run-conversion calibration builder revision"
        ) from error
    if (
        len(revision) != 40
        or any(character not in "0123456789abcdef" for character in revision)
    ):
        raise RunConversionSupportRevisionError(
            "cannot determine run-conversion calibration builder revision"
        )
    return revision


def _resolve_revision(value: Any) -> tuple[str, datetime]:
    if type(value) is not str or not 7 <= len(value) <= 40:
        raise RunConversionSupportRevisionError(
            "implementation revision must name a Git commit"
        )
    root = Path(__file__).resolve().parents[2]
    try:
        revision = subprocess.run(
            ["git", "rev-parse", "--verify", f"{value}^{{commit}}"],
            cwd=root,
            text=True,
            capture_output=True,
            check=True,
        ).stdout.strip()
        timestamp = subprocess.run(
            ["git", "show", "-s", "--format=%cI", revision],
            cwd=root,
            text=True,
            capture_output=True,
            check=True,
        ).stdout.strip()
        created_at = datetime.fromisoformat(timestamp)
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        raise RunConversionSupportRevisionError(
            "implementation revision must name a Git commit"
        ) from error
    if len(revision) != 40 or created_at.tzinfo is None:
        raise RunConversionSupportRevisionError(
            "implementation revision must name a Git commit"
        )
    return revision, created_at.astimezone(_fixed_kst())


def _fixed_kst():
    from datetime import timezone

    return timezone(_KST_OFFSET)


def _strict_datetime(value: Any, label: str) -> datetime:
    if type(value) is not datetime or value.tzinfo is None:
        raise RunConversionSupportFitError(f"{label} must be timezone-aware KST")
    try:
        offset = value.utcoffset()
    except (OverflowError, ValueError) as error:
        raise RunConversionSupportFitError(f"{label} is invalid") from error
    if offset != _KST_OFFSET:
        raise RunConversionSupportFitError(f"{label} must be timezone-aware KST")
    return value


def _training_record(conversion: Any, base: Any) -> dict[str, Any]:
    from .calibration_data import _validate_conversion_adjacency_counts

    if conversion.game_id != base.game_id or conversion.batting_team_id != base.team_id:
        raise RunConversionSupportFitError(
            "run-conversion training identities are inconsistent"
        )
    if (
        conversion.game_date != base.game_date
        or conversion.scheduled_first_pitch != base.scheduled_first_pitch
        or base.segment_id != "full_game"
        or base.completion_status != "final"
        or base.regular_season is not True
    ):
        raise RunConversionSupportFitError(
            "run-conversion training row does not match its full-game label"
        )
    first_pitch = _strict_datetime(
        conversion.scheduled_first_pitch, "scheduled_first_pitch"
    )
    feature_as_of = max(
        _strict_datetime(conversion.feature_as_of, "feature_as_of"),
        _strict_datetime(base.feature_as_of, "base feature_as_of"),
    )
    label_as_of = max(
        _strict_datetime(conversion.label_as_of, "label_as_of"),
        _strict_datetime(base.label_available_at, "base label_available_at"),
    )
    if feature_as_of >= first_pitch or label_as_of < first_pitch:
        raise RunConversionSupportFitError(
            "run-conversion training timestamps are inconsistent"
        )
    features = base.features
    labels = base.labels
    try:
        connected_pairs, _, adjacency_opportunities = (
            _validate_conversion_adjacency_counts(
                conversion.top_six_connected_pairs,
                conversion.top_six_lineup_break_count,
                conversion.top_six_adjacency_opportunities,
                label="run-conversion training top-six adjacency",
            )
        )
    except ValueError as error:
        raise RunConversionSupportFitError(
            "run-conversion training top-six adjacency is invalid"
        ) from error
    if adjacency_opportunities is None:
        raise RunConversionSupportFitError(
            "eligible run-conversion row requires top-six adjacency evidence"
        )
    adjacency_rate = connected_pairs / adjacency_opportunities
    prior_traffic = _count(features.prior_traffic, "prior_traffic")
    prior_runs = _count(features.prior_runs, "prior_runs")
    actual_traffic = _count(labels.traffic, "labels.traffic")
    actual_runs = _count(labels.runs, "labels.runs")
    if prior_traffic <= 0 or actual_traffic <= 0 or actual_runs > actual_traffic:
        raise RunConversionSupportFitError(
            "run-conversion training label counts are incoherent"
        )
    gdp_prior = _number(
        conversion.ground_ball_double_play_prior,
        "ground_ball_double_play_prior",
        minimum=0.0,
        maximum=1.0,
    )
    if gdp_prior != RUN_CONVERSION_MODEL_NEUTRAL_PRIORS[
        "ground_ball_double_play_exposure"
    ]:
        raise RunConversionSupportFitError(
            "ground-ball double-play prior does not match the frozen live contract"
        )
    priors = {
        "traffic_lift": RUN_CONVERSION_MODEL_NEUTRAL_PRIORS["traffic_lift"],
        "damage_lift": RUN_CONVERSION_MODEL_NEUTRAL_PRIORS["damage_lift"],
        "conversion_lift": RUN_CONVERSION_MODEL_NEUTRAL_PRIORS[
            "conversion_lift"
        ],
        "top_six_extra_base_hit_density": (
            conversion.top_six_extra_base_hit_prior
        ),
        "top_six_adjacency": conversion.top_six_adjacency_prior,
        "ground_ball_double_play_exposure": gdp_prior,
        "runner_advancement": RUN_CONVERSION_MODEL_NEUTRAL_PRIORS[
            "runner_advancement"
        ],
    }
    values = {
        "traffic_lift": conversion.traffic_lift,
        "damage_lift": conversion.damage_lift,
        "conversion_lift": conversion.conversion_lift,
        "top_six_extra_base_hit_density": conversion.top_six_extra_base_hit_density,
        "top_six_adjacency": adjacency_rate,
        "ground_ball_double_play_exposure": conversion.ground_ball_double_play_rate,
        "runner_advancement": None,
    }
    opportunities = {
        "traffic_lift": conversion.traffic_lift_opportunities,
        "damage_lift": conversion.damage_lift_opportunities,
        "conversion_lift": conversion.conversion_lift_opportunities,
        "top_six_extra_base_hit_density": conversion.top_six_extra_base_hit_opportunities,
        "top_six_adjacency": conversion.top_six_adjacency_opportunities,
        "ground_ball_double_play_exposure": conversion.ground_ball_double_play_opportunities,
        "runner_advancement": 0,
    }
    if any(
        value is None
        for name in RUN_CONVERSION_COMPONENTS
        if name not in _RUNTIME_UNAVAILABLE_COMPONENTS
        for value in (values[name], priors[name], opportunities[name])
    ):
        raise RunConversionSupportFitError(
            "eligible run-conversion row requires complete component evidence"
        )
    parsed_values = {
        name: (
            None
            if values[name] is None
            else _number(values[name], name, minimum=-1.0, maximum=1.0)
        )
        for name in RUN_CONVERSION_COMPONENTS
    }
    parsed_opportunities = {
        name: _count(opportunities[name], f"{name}.opportunities")
        for name in RUN_CONVERSION_COMPONENTS
    }
    parsed_priors = {
        name: _number(priors[name], f"{name}.prior", minimum=-1.0, maximum=1.0)
        for name in RUN_CONVERSION_COMPONENTS
    }
    if any(
        parsed_opportunities[name] <= 0
        for name in RUN_CONVERSION_COMPONENTS
        if name not in _RUNTIME_UNAVAILABLE_COMPONENTS
    ):
        raise RunConversionSupportFitError(
            "eligible run-conversion row requires positive opportunities"
        )
    visual_players = _count(conversion.visual_players, "visual_players", maximum=9)
    lineup_size = _count(conversion.lineup_size, "lineup_size", maximum=9)
    effective_pa = _count(
        conversion.effective_plate_appearances, "effective_plate_appearances"
    )
    if lineup_size != 9 or visual_players > lineup_size or effective_pa <= 0:
        raise RunConversionSupportFitError(
            "run-conversion coverage counts are incoherent"
        )
    if visual_players < RUN_CONVERSION_MINIMUM_VISUAL_PLAYERS:
        raise RunConversionSupportFitError(
            "run-conversion training row has insufficient Visual coverage"
        )
    source_hashes = tuple(
        sorted(set(conversion.source_sha256) | set(base.source_hashes))
    )
    if not source_hashes or any(not _is_sha256(value) for value in source_hashes):
        raise RunConversionSupportFitError(
            "run-conversion training source lineage is invalid"
        )
    return {
        "identity": (conversion.game_id, conversion.batting_team_id),
        "game_date": conversion.game_date,
        "scheduled_first_pitch": first_pitch,
        "feature_as_of": feature_as_of,
        "label_as_of": label_as_of,
        "source_sha256": source_hashes,
        "values": parsed_values,
        "priors": parsed_priors,
        "opportunities": parsed_opportunities,
        "visual_players": visual_players,
        "effective_plate_appearances": effective_pa,
        "target": actual_runs / actual_traffic - prior_runs / prior_traffic,
    }


def _training_records(rows: Sequence[Any]) -> tuple[dict[str, Any], ...]:
    from .calibration_data import ConversionSupportTrainingRow
    from .training_data import TeamGameSegmentRow

    if type(rows) not in (tuple, list):
        raise RunConversionSupportFitError("rows must be a list or tuple")
    conversions = {}
    bases = {}
    for row in rows:
        if type(row) is ConversionSupportTrainingRow:
            if not _INITIAL_TRAINING_WINDOW[0] <= row.game_date <= _INITIAL_TRAINING_WINDOW[1]:
                continue
            if row.exclusion_reasons:
                continue
            key = (row.game_id, row.batting_team_id)
            if key in conversions:
                raise RunConversionSupportFitError(
                    "duplicate run-conversion training row identity"
                )
            conversions[key] = row
        elif type(row) is TeamGameSegmentRow:
            if (
                not _INITIAL_TRAINING_WINDOW[0] <= row.game_date <= _INITIAL_TRAINING_WINDOW[1]
                or row.segment_id != "full_game"
            ):
                continue
            key = (row.game_id, row.team_id)
            if key in bases:
                raise RunConversionSupportFitError(
                    "duplicate run-conversion base row identity"
                )
            bases[key] = row
        else:
            raise RunConversionSupportFitError(
                "rows contain an unsupported training row type"
            )
    if not set(conversions) <= set(bases):
        raise RunConversionSupportFitError(
            "run-conversion training rows must have exact full-game labels"
        )
    records = tuple(
        sorted(
            (_training_record(conversions[key], bases[key]) for key in conversions),
            key=lambda row: (
                row["game_date"],
                row["scheduled_first_pitch"],
                row["identity"],
            ),
        )
    )
    if not RUN_CONVERSION_MINIMUM_TRAINING_ROWS <= len(records) <= _MAX_TRAINING_PAIRS:
        raise RunConversionSupportFitError(
            "run-conversion fit requires "
            f"{RUN_CONVERSION_MINIMUM_TRAINING_ROWS} to "
            f"{_MAX_TRAINING_PAIRS} paired rows"
        )
    return records


def _temporal_folds(records: Sequence[Mapping[str, Any]]) -> tuple[tuple[dict[str, Any], ...], ...]:
    count = len(records)
    boundaries = tuple(round(count * fraction / 4) for fraction in range(1, 5))
    folds = []
    start = 0
    for index in range(_EXPECTED_FORWARD_FOLDS):
        train_end = boundaries[index]
        validation_end = boundaries[index + 1]
        validation_start = records[train_end]["scheduled_first_pitch"]
        training = tuple(
            row
            for row in records[:train_end]
            if row["label_as_of"] < validation_start
        )
        validation = tuple(records[train_end:validation_end])
        if not training or not validation:
            raise RunConversionSupportFitError(
                "run-conversion fit cannot form three forward temporal folds"
            )
        folds.append((training, validation))
        start = validation_end
    if start != count:
        raise RunConversionSupportFitError(
            "run-conversion temporal folds do not cover the training cohort"
        )
    return tuple(folds)


def _quantile(values: Sequence[float], probability: float) -> float:
    ordered = sorted(float(value) for value in values)
    if not ordered:
        raise RunConversionSupportFitError("cannot fit an empty quantile")
    position = (len(ordered) - 1) * probability
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    weight = position - lower
    return ordered[lower] * (1.0 - weight) + ordered[upper] * weight


def _component_weights(rows: Sequence[Mapping[str, Any]]) -> dict[str, float]:
    raw = {}
    for name in RUN_CONVERSION_COMPONENTS:
        observed = [
            row for row in rows
            if row["values"][name] is not None
            and row["opportunities"][name] > 0
        ]
        if not observed:
            raw[name] = 0.0
            continue
        targets = [row["target"] for row in observed]
        target_mean = math.fsum(targets) / len(targets)
        values = [
            row["values"][name] - row["priors"][name]
            for row in observed
        ]
        mean = math.fsum(values) / len(values)
        variance = math.fsum((value - mean) ** 2 for value in values)
        target_variance = math.fsum((target - target_mean) ** 2 for target in targets)
        if variance <= 0.0 or target_variance <= 0.0:
            raw[name] = 0.0
        else:
            correlation = math.fsum(
                (value - mean) * (target - target_mean)
                for value, target in zip(values, targets)
            ) / math.sqrt(variance * target_variance)
            direction = RUN_CONVERSION_COMPONENT_DIRECTIONS[name]
            raw[name] = (
                max(0.0, correlation)
                if direction > 0
                else min(0.0, correlation)
            )
    total = math.fsum(abs(value) for value in raw.values())
    if total <= 1e-12:
        raise RunConversionSupportFitError(
            "run-conversion training rows have no fitted component signal"
        )
    return {name: raw[name] / total for name in RUN_CONVERSION_COMPONENTS}


def _opportunity_scales(rows: Sequence[Mapping[str, Any]]) -> dict[str, float]:
    result = {}
    for name in RUN_CONVERSION_COMPONENTS:
        observed = [
            row["opportunities"][name]
            for row in rows
            if row["opportunities"][name] > 0
        ]
        result[name] = max(1.0, _quantile(observed, 0.5)) if observed else 1.0
    result["visual_coverage"] = max(
        1.0, _quantile([row["visual_players"] for row in rows], 0.5)
    )
    result["effective_plate_appearances"] = max(
        1.0,
        _quantile([row["effective_plate_appearances"] for row in rows], 0.5),
    )
    return result


def _confidence_weights(rows: Sequence[Mapping[str, Any]]) -> dict[str, float]:
    raw = {
        name: math.fsum(
            math.log1p(row["opportunities"][name]) for row in rows
        ) / len(rows)
        for name in RUN_CONVERSION_COMPONENTS
    }
    raw["visual_coverage"] = math.fsum(
        math.log1p(row["visual_players"]) for row in rows
    ) / len(rows)
    raw["effective_plate_appearances"] = math.fsum(
        math.log1p(row["effective_plate_appearances"]) for row in rows
    ) / len(rows)
    total = math.fsum(raw.values())
    return {name: raw[name] / total for name in RUN_CONVERSION_CONFIDENCE_FEATURES}


def _record_confidence(
    row: Mapping[str, Any], weights: Mapping[str, float], scales: Mapping[str, float]
) -> float:
    values = {
        name: min(1.0, row["opportunities"][name] / scales[name])
        for name in RUN_CONVERSION_COMPONENTS
    }
    values["visual_coverage"] = min(
        1.0, row["visual_players"] / scales["visual_coverage"]
    )
    values["effective_plate_appearances"] = min(
        1.0,
        row["effective_plate_appearances"]
        / scales["effective_plate_appearances"],
    )
    return math.fsum(weights[name] * values[name] for name in weights)


def _fit_fold(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    weights = _component_weights(rows)
    confidence_weights = _confidence_weights(rows)
    scales = _opportunity_scales(rows)
    return {
        "component_weights": weights,
        "confidence_weights": confidence_weights,
        "opportunity_scales": scales,
    }


def _validation_prediction(
    row: Mapping[str, Any], fit: Mapping[str, Any]
) -> dict[str, float]:
    score = math.fsum(
        fit["component_weights"][name]
        * (row["values"][name] - row["priors"][name])
        for name in RUN_CONVERSION_COMPONENTS
        if row["values"][name] is not None
        and row["opportunities"][name] > 0
    )
    confidence = _record_confidence(
        row,
        fit["confidence_weights"],
        fit["opportunity_scales"],
    )
    visual_peak = max(
        row["values"][name] for name in VISUAL_ACTIVATION_COMPONENTS
    )
    return {
        "score": score,
        "confidence": confidence,
        "visual_peak": visual_peak,
        "target": row["target"],
    }


def _validation_selection(
    folds: Sequence[tuple[Sequence[Mapping[str, Any]], Sequence[Mapping[str, Any]]]],
    *,
    seed: int,
) -> tuple[tuple[dict[str, Any], ...], tuple[float, ...], tuple[dict[str, float], ...]]:
    rng = random.Random(seed)
    fits: list[dict[str, Any]] = []
    fit_weights: list[float] = []
    selection_rows: list[dict[str, float]] = []
    for training, validation in folds:
        fit = _fit_fold(training)
        predictions = tuple(
            _validation_prediction(row, fit) for row in validation
        )
        if not predictions:
            raise RunConversionSupportFitError(
                "run-conversion forward fold has no validation rows"
            )
        bootstrap = tuple(
            predictions[rng.randrange(len(predictions))]
            for _ in range(len(predictions))
        )
        selected = (*predictions, *bootstrap)
        validation_loss = math.fsum(
            (row["score"] - row["target"]) ** 2 for row in selected
        ) / len(selected)
        fits.append(fit)
        fit_weights.append(1.0 / (1e-9 + validation_loss))
        selection_rows.extend(selected)
    total = math.fsum(fit_weights)
    if not math.isfinite(total) or total <= 0.0:
        raise RunConversionSupportFitError(
            "run-conversion validation weights are invalid"
        )
    return (
        tuple(fits),
        tuple(weight / total for weight in fit_weights),
        tuple(selection_rows),
    )


def _rounded(value: float) -> float:
    return round(float(value), 12)


def _unit_l1_rounded(
    values: Mapping[str, float], names: Sequence[str]
) -> dict[str, float]:
    rounded = {name: _rounded(values[name]) for name in names}
    anchor = max(names, key=lambda name: abs(values[name]))
    remainder = 1.0 - math.fsum(
        abs(rounded[name]) for name in names if name != anchor
    )
    if remainder <= 0.0:
        raise RunConversionSupportFitError(
            "rounded component weights cannot retain unit L1 norm"
        )
    rounded[anchor] = _rounded(math.copysign(remainder, values[anchor]))
    return rounded


def _average_mapping(
    fits: Sequence[Mapping[str, Any]],
    fit_weights: Sequence[float],
    field: str,
    names: Sequence[str],
) -> dict[str, float]:
    return {
        name: math.fsum(
            weight * fit[field][name]
            for fit, weight in zip(fits, fit_weights)
        )
        for name in names
    }


def fit_run_conversion_support(
    rows: Sequence[Any], *, revision: str, seed: int
) -> dict[str, Any]:
    """Fit support weights and thresholds from forward training folds only."""

    full_revision, created_at = _resolve_revision(revision)
    if full_revision != calibration_builder_revision(require_clean=False):
        raise RunConversionSupportRevisionError(
            "implementation revision must equal the current run-conversion builder revision"
        )
    if type(seed) is not int or not 0 <= seed <= (1 << 64) - 1:
        raise RunConversionSupportFitError(
            "seed must be an unsigned 64-bit integer"
        )
    records = _training_records(rows)
    folds = _temporal_folds(records)
    fits, fit_weights, selection_rows = _validation_selection(
        folds, seed=seed
    )
    component_weights = _average_mapping(
        fits, fit_weights, "component_weights", RUN_CONVERSION_COMPONENTS
    )
    component_total = math.fsum(abs(value) for value in component_weights.values())
    if component_total <= 1e-12:
        raise RunConversionSupportFitError(
            "forward folds do not retain a stable component signal"
        )
    component_weights = {
        name: value / component_total for name, value in component_weights.items()
    }
    confidence_weights = _average_mapping(
        fits,
        fit_weights,
        "confidence_weights",
        RUN_CONVERSION_CONFIDENCE_FEATURES,
    )
    confidence_total = math.fsum(confidence_weights.values())
    confidence_weights = {
        name: value / confidence_total for name, value in confidence_weights.items()
    }
    opportunity_scales = _average_mapping(
        fits,
        fit_weights,
        "opportunity_scales",
        RUN_CONVERSION_CONFIDENCE_FEATURES,
    )
    activation_values = [
        row["visual_peak"]
        for row in selection_rows
        if row["visual_peak"] > 0.0
    ]
    if not activation_values:
        raise RunConversionSupportFitError(
            "run-conversion validation folds have no positive Visual activation signal"
        )
    supported_scores = [
        row["score"] for row in selection_rows if row["target"] > 0.0
    ]
    all_scores = [row["score"] for row in selection_rows]
    supported_confidences = [
        row["confidence"] for row in selection_rows if row["target"] > 0.0
    ]
    all_confidences = [row["confidence"] for row in selection_rows]
    artifact = {
        "schema_version": RUN_CONVERSION_SUPPORT_SCHEMA,
        "created_at": created_at.isoformat(),
        "training_start": _INITIAL_TRAINING_WINDOW[0].isoformat(),
        "training_end": _INITIAL_TRAINING_WINDOW[1].isoformat(),
        "source_sha256": sorted(
            {source for row in records for source in row["source_sha256"]}
        ),
        "eligible_rows": len(records),
        "forward_fold_count": len(folds),
        "target_definition": _TARGET_DEFINITION,
        "feature_names": list(RUN_CONVERSION_COMPONENTS),
        "component_weights": _unit_l1_rounded(
            component_weights, RUN_CONVERSION_COMPONENTS
        ),
        "confidence_weights": {
            name: _rounded(confidence_weights[name])
            for name in RUN_CONVERSION_CONFIDENCE_FEATURES
        },
        "opportunity_scales": {
            name: _rounded(opportunity_scales[name])
            for name in RUN_CONVERSION_CONFIDENCE_FEATURES
        },
        "activation_threshold": _rounded(
            _quantile(activation_values, 0.25)
        ),
        "support_threshold": _rounded(
            _quantile(supported_scores or all_scores, 0.5)
        ),
        "minimum_confidence": _rounded(
            _quantile(supported_confidences or all_confidences, 0.25)
        ),
        "implementation_revision": full_revision,
        "seed": seed,
    }
    if artifact["activation_threshold"] <= 0.0:
        raise RunConversionSupportFitError(
            "fitted activation threshold is below artifact precision"
        )
    last_confidence = RUN_CONVERSION_CONFIDENCE_FEATURES[-1]
    artifact["confidence_weights"][last_confidence] = _rounded(
        1.0
        - math.fsum(
            artifact["confidence_weights"][name]
            for name in RUN_CONVERSION_CONFIDENCE_FEATURES[:-1]
        )
    )
    artifact["sha256"] = _artifact_hash(artifact)
    _validate_artifact_mapping(artifact)
    return artifact


def _snapshot_object(snapshot: Mapping[str, Any] | bytes) -> dict[str, Any]:
    if type(snapshot) is dict:
        return deepcopy(snapshot)
    if type(snapshot) is not bytes:
        raise RunConversionSupportError(
            "run-conversion support snapshot must be bytes or a dict"
        )

    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise RunConversionSupportError(
                    f"duplicate run-conversion support artifact key: {key}"
                )
            result[key] = value
        return result

    try:
        value = json.loads(
            snapshot.decode("utf-8"),
            object_pairs_hook=unique,
            parse_constant=lambda constant: (_ for _ in ()).throw(
                RunConversionSupportError(
                    f"nonfinite run-conversion JSON constant: {constant}"
                )
            ),
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RunConversionSupportError(
            "run-conversion support snapshot is malformed"
        ) from error
    if type(value) is not dict:
        raise RunConversionSupportError(
            "run-conversion support snapshot must contain an object"
        )
    return value


def load_run_conversion_support(
    snapshot: Mapping[str, Any] | bytes,
    *,
    scheduled_first_pitch: datetime,
    max_age_days: int,
) -> RunConversionSupportArtifact:
    """Strictly validate one frozen run-conversion support artifact."""

    artifact = _validate_artifact_mapping(_snapshot_object(snapshot))
    if type(scheduled_first_pitch) is not datetime or scheduled_first_pitch.tzinfo is None:
        raise RunConversionSupportError(
            "scheduled_first_pitch must be timezone-aware"
        )
    if type(max_age_days) is not int or not 0 <= max_age_days <= 36_500:
        raise RunConversionSupportError("max_age_days is invalid")
    try:
        created_at = datetime.fromisoformat(artifact["created_at"])
        training_start = date.fromisoformat(artifact["training_start"])
        training_end = date.fromisoformat(artifact["training_end"])
    except (TypeError, ValueError) as error:
        raise RunConversionSupportError(
            "run-conversion support timestamp or date is invalid"
        ) from error
    if created_at.tzinfo is None:
        raise RunConversionSupportError(
            "run-conversion support created_at must be timezone-aware"
        )
    if (training_start, training_end) != _INITIAL_TRAINING_WINDOW:
        raise RunConversionSupportError(
            "run-conversion support training boundary is invalid"
        )
    try:
        age = scheduled_first_pitch - created_at
        maximum_age = timedelta(days=max_age_days)
    except (OverflowError, TypeError, ValueError) as error:
        raise RunConversionSupportError(
            "run-conversion support artifact age is invalid"
        ) from error
    if age < timedelta(0):
        raise RunConversionSupportError(
            "run-conversion support artifact is future-dated"
        )
    if age > maximum_age:
        raise RunConversionSupportError("run-conversion support artifact is stale")
    current_revision = calibration_builder_revision(require_clean=False)
    if artifact["implementation_revision"] != current_revision:
        raise RunConversionSupportRevisionError(
            "run-conversion support artifact does not match the current builder revision"
        )
    return RunConversionSupportArtifact(
        schema_version=artifact["schema_version"],
        created_at=created_at,
        training_start=training_start,
        training_end=training_end,
        source_sha256=tuple(artifact["source_sha256"]),
        eligible_rows=artifact["eligible_rows"],
        forward_fold_count=artifact["forward_fold_count"],
        target_definition=artifact["target_definition"],
        feature_names=tuple(artifact["feature_names"]),
        component_weights=MappingProxyType(dict(artifact["component_weights"])),
        confidence_weights=MappingProxyType(dict(artifact["confidence_weights"])),
        opportunity_scales=MappingProxyType(dict(artifact["opportunity_scales"])),
        activation_threshold=artifact["activation_threshold"],
        support_threshold=artifact["support_threshold"],
        minimum_confidence=artifact["minimum_confidence"],
        implementation_revision=artifact["implementation_revision"],
        seed=artifact["seed"],
        sha256=artifact["sha256"],
    )


def open_run_conversion_support_output(path: Any) -> Any:
    """Use the shared pinned-input and atomic fitted-output transaction."""

    from .first_five_calibration import FirstFiveCalibrationOutput

    return FirstFiveCalibrationOutput(path)


def _numeric_component(value: Any, name: str) -> dict[str, Any]:
    if not isinstance(value, Mapping) or set(value) != _NUMERIC_COMPONENT_FIELDS:
        raise RunConversionSupportError(f"{name} component fields are invalid")
    opportunities = _count(value["opportunities"], f"{name}.opportunities")
    if type(value["observed"]) is not bool or type(value["eligible"]) is not bool:
        raise RunConversionSupportError(f"{name} flags must be boolean")
    minimum = (
        -1.0 if name in VISUAL_ACTIVATION_COMPONENTS else 0.0
    )
    prior = _number(
        value["prior"], f"{name}.prior", minimum=minimum, maximum=1.0
    )
    raw = value["value"]
    parsed = (
        None
        if raw is None
        else _number(raw, f"{name}.value", minimum=minimum, maximum=1.0)
    )
    if parsed is not None and opportunities == 0:
        raise RunConversionSupportError(
            f"{name} cannot expose a value without opportunities"
        )
    if value["observed"] != (parsed is not None):
        raise RunConversionSupportError(
            f"{name} observed flag and evidence are inconsistent"
        )
    if value["eligible"] and not value["observed"]:
        raise RunConversionSupportError(
            f"{name} cannot be eligible without observed evidence"
        )
    if name == "runner_advancement" and (
        parsed is not None
        or opportunities != 0
        or value["observed"]
        or value["eligible"]
        or prior != RUN_CONVERSION_MODEL_NEUTRAL_PRIORS["runner_advancement"]
    ):
        raise RunConversionSupportError(
            "runner_advancement is unavailable in run-conversion-gate.v2"
        )
    return {
        "value": parsed,
        "opportunities": opportunities,
        "prior": prior,
        "observed": value["observed"],
        "eligible": value["eligible"],
    }


def _adjacency_component(value: Any) -> dict[str, Any]:
    name = "top_six_adjacency"
    if not isinstance(value, Mapping) or set(value) != _ADJACENCY_FIELDS:
        raise RunConversionSupportError(f"{name} component fields are invalid")
    opportunities = _count(value["opportunities"], f"{name}.opportunities", maximum=5)
    connected = _count(value["connected_pairs"], f"{name}.connected_pairs", maximum=5)
    breaks = _count(value["lineup_break_count"], f"{name}.lineup_break_count", maximum=5)
    if connected + breaks != opportunities:
        raise RunConversionSupportError("top_six_adjacency counts are inconsistent")
    if type(value["observed"]) is not bool or type(value["eligible"]) is not bool:
        raise RunConversionSupportError(f"{name} flags must be boolean")
    if value["observed"] != (opportunities > 0):
        raise RunConversionSupportError(
            "top_six_adjacency observed flag and evidence are inconsistent"
        )
    if value["eligible"] and not value["observed"]:
        raise RunConversionSupportError(
            "top_six_adjacency cannot be eligible without observed evidence"
        )
    if value["observed"] != value["eligible"]:
        raise RunConversionSupportError(
            "top_six_adjacency must be observed and eligible together"
        )
    expected_opportunities = 5 if value["observed"] else 0
    if opportunities != expected_opportunities:
        raise RunConversionSupportError(
            "top_six_adjacency opportunities must be zero or five"
        )
    return {
        "connected_pairs": connected,
        "lineup_break_count": breaks,
        "opportunities": opportunities,
        "prior": _number(value["prior"], f"{name}.prior", minimum=0.0, maximum=1.0),
        "observed": value["observed"],
        "eligible": value["eligible"],
    }


def _side_evidence(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping) or set(value) != _SIDE_EVIDENCE_FIELDS:
        raise RunConversionSupportError(
            "run-conversion side evidence fields are invalid"
        )
    components = value["components"]
    if not isinstance(components, Mapping) or set(components) != set(
        RUN_CONVERSION_COMPONENTS
    ):
        raise RunConversionSupportError(
            "run-conversion side component names are invalid"
        )
    parsed_components = {
        name: (
            _adjacency_component(components[name])
            if name == "top_six_adjacency"
            else _numeric_component(components[name], name)
        )
        for name in RUN_CONVERSION_COMPONENTS
    }
    coverage = value["coverage"]
    if not isinstance(coverage, Mapping) or set(coverage) != _COVERAGE_FIELDS:
        raise RunConversionSupportError(
            "run-conversion coverage fields are invalid"
        )
    lineup_size = _count(coverage["lineup_size"], "coverage.lineup_size", maximum=9)
    visual_players = _count(
        coverage["visual_players"], "coverage.visual_players", maximum=9
    )
    effective_pa = _count(
        coverage["effective_plate_appearances"],
        "coverage.effective_plate_appearances",
    )
    if lineup_size != 9 or visual_players > lineup_size:
        raise RunConversionSupportError("run-conversion coverage counts are inconsistent")
    return {
        "components": parsed_components,
        "coverage": {
            "visual_players": visual_players,
            "lineup_size": lineup_size,
            "effective_plate_appearances": effective_pa,
        },
    }


def _component_delta(name: str, value: Mapping[str, Any]) -> float | None:
    if not value["observed"] or not value["eligible"]:
        return None
    if name == "top_six_adjacency":
        opportunities = value["opportunities"]
        if opportunities <= 0:
            return None
        return value["connected_pairs"] / opportunities - value["prior"]
    raw = value["value"]
    return None if raw is None else raw - value["prior"]


def _response_active(evidence: Mapping[str, Any], threshold: float) -> bool:
    if (
        evidence["coverage"]["visual_players"]
        < RUN_CONVERSION_MINIMUM_VISUAL_PLAYERS
    ):
        return False
    return any(
        component["eligible"]
        and component["value"] is not None
        and component["value"] >= threshold
        for name in VISUAL_ACTIVATION_COMPONENTS
        for component in (evidence["components"][name],)
    )


def _legacy_response_active(evidence: Mapping[str, Any]) -> bool:
    if (
        evidence["coverage"]["visual_players"]
        < RUN_CONVERSION_MINIMUM_VISUAL_PLAYERS
    ):
        return False
    return any(
        component["observed"]
        and component["value"] is not None
        and component["value"] > 0.0
        for name in VISUAL_ACTIVATION_COMPONENTS
        for component in (evidence["components"][name],)
    )


def _confidence(evidence: Mapping[str, Any], artifact: Mapping[str, Any]) -> float:
    weights = artifact["confidence_weights"]
    scales = artifact["opportunity_scales"]
    values = {
        name: min(
            1.0,
            evidence["components"][name]["opportunities"] / scales[name],
        )
        if evidence["components"][name]["observed"]
        and evidence["components"][name]["eligible"]
        else 0.0
        for name in RUN_CONVERSION_COMPONENTS
    }
    values["visual_coverage"] = min(
        1.0,
        evidence["coverage"]["visual_players"] / scales["visual_coverage"],
    )
    values["effective_plate_appearances"] = min(
        1.0,
        evidence["coverage"]["effective_plate_appearances"]
        / scales["effective_plate_appearances"],
    )
    return round(
        math.fsum(weights[name] * values[name] for name in weights), 12
    )


def _available_side(
    evidence: Mapping[str, Any], artifact: Mapping[str, Any]
) -> dict[str, Any]:
    score = math.fsum(
        artifact["component_weights"][name] * delta
        for name in RUN_CONVERSION_COMPONENTS
        for delta in (_component_delta(name, evidence["components"][name]),)
        if delta is not None
    )
    score = round(score, 12)
    confidence = _confidence(evidence, artifact)
    active = _response_active(evidence, artifact["activation_threshold"])
    supported = (
        active
        and score >= artifact["support_threshold"]
        and confidence >= artifact["minimum_confidence"]
    )
    return {
        "response_active": active,
        "supported": supported,
        "conversion_support_score": score,
        "confidence": confidence,
        "activation_threshold": artifact["activation_threshold"],
        "support_threshold": artifact["support_threshold"],
        "minimum_confidence": artifact["minimum_confidence"],
        "components": deepcopy(evidence["components"]),
        "coverage": deepcopy(evidence["coverage"]),
    }


def _unavailable_side(evidence: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "response_active": _legacy_response_active(evidence),
        "supported": False,
        "conversion_support_score": None,
        "confidence": 0.0,
        "activation_threshold": None,
        "support_threshold": None,
        "minimum_confidence": None,
        "components": deepcopy(evidence["components"]),
        "coverage": deepcopy(evidence["coverage"]),
    }


def _gate_side(value: Any, *, status: str) -> dict[str, Any]:
    expected = {
        "response_active",
        "supported",
        "conversion_support_score",
        "confidence",
        "activation_threshold",
        "support_threshold",
        "minimum_confidence",
        "components",
        "coverage",
    }
    if not isinstance(value, Mapping) or set(value) != expected:
        raise RunConversionSupportError(
            "run-conversion gate side fields are invalid"
        )
    if type(value["response_active"]) is not bool or type(value["supported"]) is not bool:
        raise RunConversionSupportError(
            "run-conversion gate side flags must be boolean"
        )
    evidence = _side_evidence(
        {"components": value["components"], "coverage": value["coverage"]}
    )
    if status == "artifact_unavailable":
        confidence = _number(
            value["confidence"], "confidence", minimum=0.0, maximum=1.0
        )
        if (
            value["conversion_support_score"] is not None
            or value["activation_threshold"] is not None
            or value["support_threshold"] is not None
            or value["minimum_confidence"] is not None
            or confidence != 0.0
            or value["supported"] is not False
        ):
            raise RunConversionSupportError(
                "unavailable run-conversion gate side is inconsistent"
            )
        expected_active = _legacy_response_active(evidence)
        score = activation = support = minimum_confidence = None
    else:
        score = _number(
            value["conversion_support_score"],
            "conversion_support_score",
            minimum=-2.0,
            maximum=2.0,
        )
        confidence = _number(
            value["confidence"], "confidence", minimum=0.0, maximum=1.0
        )
        activation = _number(
            value["activation_threshold"],
            "activation_threshold",
            minimum=0.0,
            maximum=1.0,
        )
        if activation <= 0.0:
            raise RunConversionSupportError(
                "activation_threshold must be strictly positive"
            )
        support = _number(
            value["support_threshold"],
            "support_threshold",
            minimum=-2.0,
            maximum=2.0,
        )
        minimum_confidence = _number(
            value["minimum_confidence"],
            "minimum_confidence",
            minimum=0.0,
            maximum=1.0,
        )
        expected_active = _response_active(evidence, activation)
        if value["supported"] and (
            not expected_active
            or score < support
            or confidence < minimum_confidence
        ):
            raise RunConversionSupportError(
                "available run-conversion support claim is inconsistent"
            )
    if value["response_active"] is not expected_active:
        raise RunConversionSupportError(
            "run-conversion response_active claim is inconsistent"
        )
    return {
        "response_active": value["response_active"],
        "supported": value["supported"],
        "conversion_support_score": score,
        "confidence": confidence,
        "activation_threshold": activation,
        "support_threshold": support,
        "minimum_confidence": minimum_confidence,
        "components": evidence["components"],
        "coverage": evidence["coverage"],
    }


def _materialize_gate_value(
    value: Any, *, active: set[int] | None = None, depth: int = 0
) -> Any:
    if not isinstance(value, Mapping):
        return value
    if depth >= 64:
        raise RunConversionSupportError(
            "run-conversion gate nesting depth exceeds 64"
        )
    if active is None:
        active = set()
    identity = id(value)
    if identity in active:
        raise RunConversionSupportError("run-conversion gate is cyclic")
    active.add(identity)
    try:
        return {
            key: _materialize_gate_value(item, active=active, depth=depth + 1)
            for key, item in value.items()
        }
    finally:
        active.remove(identity)


def _materialize_mapping(value: Any, *, label: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise RunConversionSupportError(
            f"run-conversion {label} must be a mapping"
        )
    try:
        materialized = _materialize_gate_value(value)
    except RunConversionSupportError:
        raise
    except Exception as error:
        raise RunConversionSupportError(
            f"could not materialize run-conversion {label} mapping"
        ) from error
    if type(materialized) is not dict:
        raise RunConversionSupportError(
            f"run-conversion {label} must materialize as a dict"
        )
    return materialized


def normalize_run_conversion_gate(value: Any) -> dict[str, Any]:
    """Read exact v2 and historical boolean-side gate contracts."""

    value = _materialize_mapping(value, label="gate")
    if "schema_version" not in value:
        if set(value) != {"home", "away"}:
            raise RunConversionSupportError(
                "legacy run-conversion gate must contain home and away"
            )
        result = {
            "schema_version": "run-conversion-gate.v1",
            "status": "available",
            "reason": "run_conversion_gate_failed",
        }
        for side in ("home", "away"):
            raw = value[side]
            if type(raw) is bool:
                supported = raw
            elif isinstance(raw, Mapping) and "supported" in raw:
                allowed = {
                    "supported",
                    "traffic_lift",
                    "damage_lift",
                    "conversion_lift",
                }
                if not set(raw) <= allowed or type(raw["supported"]) is not bool:
                    raise RunConversionSupportError(
                        "legacy run-conversion supported flag is invalid"
                    )
                for name in set(raw) - {"supported"}:
                    _number(
                        raw[name],
                        f"legacy {side}.{name}",
                        minimum=-1.0,
                        maximum=1.0,
                    )
                supported = raw["supported"]
            else:
                raise RunConversionSupportError(
                    "legacy run-conversion side must be boolean"
                )
            result[side] = {
                "response_active": True,
                "supported": supported,
            }
        return result

    expected_outer = {
        "schema_version",
        "status",
        "reason",
        "home",
        "away",
        "aggregation_policy",
    }
    if set(value) != expected_outer or value["schema_version"] != RUN_CONVERSION_GATE_SCHEMA:
        raise RunConversionSupportError(
            "run-conversion gate v2 fields or schema are invalid"
        )
    status = value["status"]
    if status not in {"available", "artifact_unavailable"}:
        raise RunConversionSupportError("run-conversion gate status is invalid")
    expected_reason = (
        None if status == "available" else RUN_CONVERSION_UNAVAILABLE_REASON
    )
    if value["reason"] != expected_reason:
        raise RunConversionSupportError("run-conversion gate reason is invalid")
    if (
        not isinstance(value["aggregation_policy"], Mapping)
        or dict(value["aggregation_policy"]) != dict(AGGREGATION_POLICY)
    ):
        raise RunConversionSupportError(
            "run-conversion gate aggregation_policy is invalid"
        )
    return {
        "schema_version": RUN_CONVERSION_GATE_SCHEMA,
        "status": status,
        "reason": expected_reason,
        "home": _gate_side(value["home"], status=status),
        "away": _gate_side(value["away"], status=status),
        "aggregation_policy": dict(AGGREGATION_POLICY),
    }


def build_run_conversion_gate(
    home: Mapping[str, Any],
    away: Mapping[str, Any],
    artifact: Mapping[str, Any] | RunConversionSupportArtifact | None,
) -> dict[str, Any]:
    """Build the exact v2 gate without changing any score projection."""

    parsed_home = _side_evidence(_materialize_mapping(home, label="home"))
    parsed_away = _side_evidence(_materialize_mapping(away, label="away"))
    if artifact is None:
        status = "artifact_unavailable"
        reason = RUN_CONVERSION_UNAVAILABLE_REASON
        home_side = _unavailable_side(parsed_home)
        away_side = _unavailable_side(parsed_away)
    else:
        artifact_mapping = (
            artifact.as_mapping()
            if isinstance(artifact, RunConversionSupportArtifact)
            else _materialize_mapping(artifact, label="artifact")
        )
        parsed_artifact = _validate_artifact_mapping(artifact_mapping)
        if (
            parsed_artifact["implementation_revision"]
            != calibration_builder_revision(require_clean=False)
        ):
            raise RunConversionSupportRevisionError(
                "run-conversion support artifact does not match the current builder revision"
            )
        status = "available"
        reason = None
        home_side = _available_side(parsed_home, parsed_artifact)
        away_side = _available_side(parsed_away, parsed_artifact)
    return {
        "schema_version": RUN_CONVERSION_GATE_SCHEMA,
        "status": status,
        "reason": reason,
        "home": home_side,
        "away": away_side,
        "aggregation_policy": dict(AGGREGATION_POLICY),
    }


__all__ = [
    "AGGREGATION_POLICY",
    "RUN_CONVERSION_COMPONENTS",
    "RUN_CONVERSION_GATE_SCHEMA",
    "RUN_CONVERSION_MODEL_NEUTRAL_PRIORS",
    "RUN_CONVERSION_MINIMUM_VISUAL_PLAYERS",
    "RUN_CONVERSION_SUPPORT_SCHEMA",
    "RUN_CONVERSION_UNAVAILABLE_REASON",
    "RunConversionSupportArtifact",
    "RunConversionSupportError",
    "RunConversionSupportFitError",
    "RunConversionSupportRevisionError",
    "build_run_conversion_gate",
    "calibration_builder_revision",
    "fit_run_conversion_support",
    "load_run_conversion_support",
    "normalize_run_conversion_gate",
    "open_run_conversion_support_output",
]
