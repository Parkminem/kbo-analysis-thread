"""Typed configuration contract for the KBO V2 audit model."""

from datetime import date
from pathlib import Path, PurePosixPath
from typing import Literal
import unicodedata

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    ValidationInfo,
    field_validator,
    model_validator,
)
from yaml.constructor import ConstructorError
from yaml.resolver import BaseResolver


_REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
_CALIBRATION_ARTIFACT_FILENAMES = {
    "first_five_calibration_artifact": "first-five-calibration-v1.json",
    "bullpen_handoff_residual_artifact": "bullpen-handoff-residual-v1.json",
    "run_conversion_support_artifact": "run-conversion-support-v1.json",
}


def _validate_calibration_artifact_path(value: str, field_name: str) -> str:
    expected_filename = _CALIBRATION_ARTIFACT_FILENAMES[field_name]
    raw_parts = value.split("/")
    if any(unicodedata.category(character) in {"Cc", "Cf"} for character in value):
        raise ValueError(
            "calibration artifact path must not contain control or format characters"
        )
    if (
        not value
        or "\\" in value
        or any(part in {"", ".", ".."} for part in raw_parts)
    ):
        raise ValueError("calibration artifact path must be normalized")

    path = PurePosixPath(value)
    if (
        path.is_absolute()
        or path.as_posix() != value
        or len(path.parts) < 3
        or path.parts[:2] != ("data", "fitted")
        or path.name != expected_filename
    ):
        raise ValueError(
            "calibration artifact path must be a versioned repository-relative "
            "path under data/fitted"
        )

    candidate = _REPOSITORY_ROOT
    for component in path.parts:
        candidate /= component
        if candidate.is_symlink():
            raise ValueError(
                "calibration artifact path must not contain a symlink component"
            )

    fitted_root = (_REPOSITORY_ROOT / "data" / "fitted").resolve(strict=False)
    resolved = candidate.resolve(strict=False)
    if not resolved.is_relative_to(fitted_root):
        raise ValueError("calibration artifact path escapes data/fitted")
    return value


class StrictModel(BaseModel):
    """Immutable configuration model that rejects undeclared settings."""

    model_config = ConfigDict(
        extra="forbid", frozen=True, strict=True, allow_inf_nan=False
    )


class DateWindow(StrictModel):
    start: date
    end: date

    @model_validator(mode="after")
    def start_is_not_after_end(self):
        if self.start > self.end:
            raise ValueError("date window start must not be after end")
        return self


class AuditWeights(StrictModel):
    starter_survival: int = Field(ge=0, le=100)
    scoring_environment: int = Field(ge=0, le=100)
    side_margin: int = Field(ge=0, le=100)
    traffic_creation: int = Field(ge=0, le=100)
    run_conversion: int = Field(ge=0, le=100)
    bullpen_timing_effect: int = Field(ge=0, le=100)

    @model_validator(mode="after")
    def weights_total_one_hundred(self):
        if sum(self.values()) != 100:
            raise ValueError("audit component weights must total 100")
        return self

    def __getitem__(self, name: str) -> int:
        if name not in type(self).model_fields:
            raise KeyError(name)
        return getattr(self, name)

    def values(self):
        return self.model_dump().values()

    def items(self):
        return self.model_dump().items()

    def keys(self):
        return self.model_dump().keys()


class ExternalVarianceThresholds(StrictModel):
    game_errors: int = Field(ge=0)
    reliever_runs: int = Field(ge=0)
    reliever_inherited_runners: int = Field(ge=0)


class AuditConfig(StrictModel):
    expected_candidates: int = Field(gt=0)
    component_weights: AuditWeights
    minimum_components: int = Field(ge=1, le=6)
    minimum_original_weight: int = Field(ge=0, le=100)
    external_variance_thresholds: ExternalVarianceThresholds


class SimulationConfig(StrictModel):
    draws: int = Field(ge=10_000)
    seed: int
    interval_low: float = Field(ge=0, le=1)
    interval_high: float = Field(ge=0, le=1)

    @model_validator(mode="after")
    def interval_is_ordered(self):
        if self.interval_low >= self.interval_high:
            raise ValueError("simulation interval_low must be less than interval_high")
        return self


class SidePriorityConfig(StrictModel):
    calibration_status: Literal["pending", "calibrated"]
    minimum_no_tie_probability: float | None = Field(gt=0.5, lt=1.0)
    minimum_win_probability_gap: float | None = Field(gt=0.0, lt=1.0)
    require_v1_v2_direction_agreement: StrictBool

    @model_validator(mode="after")
    def thresholds_follow_calibration_status(self):
        thresholds = (
            self.minimum_no_tie_probability,
            self.minimum_win_probability_gap,
        )
        if self.calibration_status == "pending" and any(
            value is not None for value in thresholds
        ):
            raise ValueError(
                "pending side-priority calibration cannot declare numeric thresholds"
            )
        if self.calibration_status == "calibrated" and any(
            value is None for value in thresholds
        ):
            raise ValueError(
                "calibrated side-priority policy requires both numeric thresholds"
            )
        return self


class PriorityGuardrailsConfig(StrictModel):
    minimum_bullpen_confidence: float = Field(ge=0.0, le=1.0)
    weak_under_edge_ceiling: float = Field(gt=0.0, le=0.25)
    newcomer_max_outs: int = Field(ge=0, le=81)
    newcomer_max_pitch_mix_opportunities: int = Field(ge=0)
    starter_survival_minimum_edge: float = Field(ge=0.0, le=1.0)
    starter_uncertainty_threshold: float = Field(ge=0.0, le=4.0)
    full_game_bullpen_tail_advantage: float = Field(ge=0.0, le=1.0)
    late_bullpen_tail_risk_threshold: float = Field(ge=0.0, le=1.0)


class MarketConfig(StrictModel):
    full_game_handicap: Literal[1.5]
    allow_odds_as_features: StrictBool
    side_priority: SidePriorityConfig
    priority_guardrails: PriorityGuardrailsConfig

    @model_validator(mode="after")
    def preserves_odds_feature_isolation(self):
        if self.allow_odds_as_features is not False:
            raise ValueError("market allow_odds_as_features must be false")
        return self


class TrainingConfig(StrictModel):
    audit_window: DateWindow
    initial_training: DateWindow
    initial_validation: DateWindow
    ewma_half_life_days: int = Field(gt=0)


class SamplePriorConfig(StrictModel):
    initial_response_strength: float = Field(gt=0)


class LiveConfig(StrictModel):
    minimum_hitter_profiles: int = Field(ge=1, le=9)
    cycle_minimum_plate_appearances: int = Field(gt=0)
    cycle_prior_plate_appearances: float = Field(gt=0)
    cycle_max_traffic_adjustment: float = Field(ge=0, le=0.2)
    cycle_max_damage_adjustment: float = Field(ge=0, le=0.2)
    bullpen_bridge_innings: float = Field(gt=0, le=3)
    bullpen_late_innings: float = Field(gt=0, le=5)
    bullpen_quality_run_weight: float = Field(ge=0, le=1)
    context_base_confidence: float = Field(ge=0, le=1)
    bullpen_late_tail_variance_weight: float = Field(ge=0.0, le=1.0)
    first_five_calibration_artifact: str = Field(min_length=1)
    bullpen_handoff_residual_artifact: str = Field(min_length=1)
    run_conversion_support_artifact: str = Field(min_length=1)
    calibration_artifact_max_age_days: int = Field(ge=0)
    handoff_residual_mean_min: float
    handoff_residual_mean_max: float
    handoff_residual_sigma_max: float = Field(ge=0)
    handoff_upper_tail_probability_max: float = Field(ge=0, le=1)
    handoff_cluster_increment_runs_max: float = Field(ge=0)

    @field_validator(*_CALIBRATION_ARTIFACT_FILENAMES)
    @classmethod
    def calibration_artifact_path_is_safe(
        cls, value: str, info: ValidationInfo
    ) -> str:
        return _validate_calibration_artifact_path(value, info.field_name)

    @model_validator(mode="after")
    def handoff_mean_bounds_are_ordered(self):
        if self.handoff_residual_mean_min > self.handoff_residual_mean_max:
            raise ValueError(
                "handoff residual mean minimum must not exceed maximum"
            )
        return self


class SensitivityConfig(StrictModel):
    minimum_represented_games: int = Field(gt=0)
    minimum_remaining_games: int = Field(gt=0)
    c_rate_margin_percentage_points: float = Field(ge=0, le=100)


class PromotionConfig(StrictModel):
    shadow_block_size: int = Field(gt=0)
    minimum_shadow_games: int = Field(gt=0)
    minimum_completed_blocks: int = Field(ge=3)
    aggregate_c_rate_improvement_percentage_points: float = Field(ge=0, le=100)
    minimum_improved_first_three_blocks: int = Field(ge=1, le=3)
    maximum_block_regression_percentage_points: float = Field(ge=0, le=100)
    sensitivity: SensitivityConfig

    @model_validator(mode="after")
    def required_improvements_fit_completed_blocks(self):
        if self.minimum_improved_first_three_blocks > self.minimum_completed_blocks:
            raise ValueError(
                "promotion minimum_improved_first_three_blocks must not exceed "
                "minimum_completed_blocks"
            )
        return self


class ModelConfig(StrictModel):
    schema_version: Literal["2.0"]
    audit: AuditConfig
    simulation: SimulationConfig
    market: MarketConfig
    training: TrainingConfig
    sample_prior: SamplePriorConfig
    live: LiveConfig
    promotion: PromotionConfig

    @model_validator(mode="after")
    def training_windows_are_chronological(self):
        training = self.training
        if not (
            training.initial_training.end < training.initial_validation.start
            and training.initial_validation.end < training.audit_window.start
        ):
            raise ValueError(
                "training windows must satisfy initial_training < initial_validation "
                "< audit_window"
            )
        return self


class DuplicateKeySafeLoader(yaml.SafeLoader):
    """Safe YAML loader that rejects silent mapping-key overrides."""


def construct_mapping_without_duplicates(loader, node, deep=False):
    mapping = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        try:
            duplicate = key in mapping
        except TypeError as error:
            raise ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                f"found unhashable key {key!r}",
                key_node.start_mark,
            ) from error
        if duplicate:
            raise ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                f"found duplicate key {key!r}",
                key_node.start_mark,
            )
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


DuplicateKeySafeLoader.add_constructor(
    BaseResolver.DEFAULT_MAPPING_TAG, construct_mapping_without_duplicates
)


def load_config_bytes(value: bytes, *, source: str = "configuration") -> ModelConfig:
    """Validate one immutable V2 configuration byte snapshot."""
    if type(value) is not bytes:
        raise TypeError("configuration snapshot must be bytes")
    try:
        text = value.decode("utf-8")
        config_data = yaml.load(text, Loader=DuplicateKeySafeLoader)
    except (UnicodeDecodeError, yaml.YAMLError) as error:
        raise ValueError(f"invalid configuration YAML in {source}: {error}") from error
    if config_data is None:
        raise ValueError("configuration YAML must not be empty")
    if not isinstance(config_data, dict):
        raise ValueError("configuration YAML root must be a mapping")
    return ModelConfig.model_validate(config_data)


def load_config(path: Path) -> ModelConfig:
    """Load and validate a V2 model configuration file."""
    return load_config_bytes(path.read_bytes(), source=str(path))
