"""Typed configuration contract for the KBO V2 audit model."""

from collections.abc import Mapping
from datetime import date
from pathlib import Path
from types import MappingProxyType

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator
from yaml.constructor import ConstructorError
from yaml.resolver import BaseResolver


APPROVED_COMPONENT_WEIGHT_KEYS = frozenset(
    {
        "starter_survival",
        "scoring_environment",
        "side_margin",
        "traffic_creation",
        "run_conversion",
        "bullpen_timing_effect",
    }
)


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


class AuditConfig(StrictModel):
    expected_candidates: int = 73
    component_weights: Mapping[str, int]
    minimum_components: int = 4
    minimum_original_weight: int = 70

    @model_validator(mode="after")
    def weights_total_one_hundred(self):
        actual_keys = frozenset(self.component_weights)
        if actual_keys != APPROVED_COMPONENT_WEIGHT_KEYS:
            raise ValueError(
                "audit component weight keys must be exactly "
                f"{sorted(APPROVED_COMPONENT_WEIGHT_KEYS)}; got {sorted(actual_keys)}"
            )
        if sum(self.component_weights.values()) != 100:
            raise ValueError("audit component weights must total 100")
        object.__setattr__(
            self, "component_weights", MappingProxyType(dict(self.component_weights))
        )
        return self


class SimulationConfig(StrictModel):
    draws: int = Field(ge=10_000)
    seed: int
    interval_low: float = Field(default=0.15, ge=0, le=1)
    interval_high: float = Field(default=0.85, ge=0, le=1)

    @model_validator(mode="after")
    def interval_is_ordered(self):
        if self.interval_low >= self.interval_high:
            raise ValueError("simulation interval_low must be less than interval_high")
        return self


class MarketConfig(StrictModel):
    full_game_handicap: float = 1.5
    allow_odds_as_features: bool = False

    @model_validator(mode="after")
    def preserves_market_isolation(self):
        if self.full_game_handicap != 1.5:
            raise ValueError("market full_game_handicap must be 1.5")
        if self.allow_odds_as_features:
            raise ValueError("market allow_odds_as_features must be false")
        return self


class TrainingConfig(StrictModel):
    audit_window: DateWindow
    initial_training: DateWindow
    initial_validation: DateWindow
    ewma_half_life_days: int = Field(default=14, gt=0)


class SamplePriorConfig(StrictModel):
    initial_response_strength: float = Field(default=40.0, gt=0)


class SensitivityConfig(StrictModel):
    minimum_represented_games: int = Field(default=5, gt=0)
    minimum_remaining_games: int = Field(default=60, gt=0)
    c_rate_margin_percentage_points: float = Field(default=1.0, ge=0, le=100)


class PromotionConfig(StrictModel):
    shadow_block_size: int = Field(default=30, gt=0)
    minimum_shadow_games: int = Field(default=100, gt=0)
    minimum_completed_blocks: int = Field(default=3, gt=0)
    aggregate_c_rate_improvement_percentage_points: float = Field(
        default=3.0, ge=0, le=100
    )
    minimum_improved_first_three_blocks: int = Field(default=2, gt=0)
    maximum_block_regression_percentage_points: float = Field(
        default=5.0, ge=0, le=100
    )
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
    schema_version: str = Field(min_length=3, pattern=r"^[1-9]\d*\.\d+$")
    audit: AuditConfig
    simulation: SimulationConfig
    market: MarketConfig
    training: TrainingConfig
    sample_prior: SamplePriorConfig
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
        if key in mapping:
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


def load_config(path: Path) -> ModelConfig:
    """Load and validate a V2 model configuration file."""
    try:
        config_data = yaml.load(
            path.read_text(encoding="utf-8"), Loader=DuplicateKeySafeLoader
        )
    except yaml.YAMLError as error:
        raise ValueError(f"invalid configuration YAML in {path}: {error}") from error
    if config_data is None:
        raise ValueError("configuration YAML must not be empty")
    if not isinstance(config_data, dict):
        raise ValueError("configuration YAML root must be a mapping")
    return ModelConfig.model_validate(config_data)
