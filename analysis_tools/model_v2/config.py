"""Typed configuration contract for the KBO V2 audit model."""

from datetime import date
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator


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

    model_config = ConfigDict(extra="forbid", frozen=True)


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
    component_weights: dict[str, int]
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
        return self


class SimulationConfig(StrictModel):
    draws: int = Field(ge=10_000)
    seed: int
    interval_low: float = 0.15
    interval_high: float = 0.85

    @model_validator(mode="after")
    def interval_is_ordered(self):
        if self.interval_low >= self.interval_high:
            raise ValueError("simulation interval_low must be less than interval_high")
        return self


class MarketConfig(StrictModel):
    full_game_handicap: float = 1.5
    allow_odds_as_features: bool = False


class TrainingConfig(StrictModel):
    audit_window: DateWindow
    initial_training: DateWindow
    initial_validation: DateWindow
    ewma_half_life_days: int = 14


class SamplePriorConfig(StrictModel):
    initial_response_strength: float = 40.0


class SensitivityConfig(StrictModel):
    minimum_represented_games: int = 5
    minimum_remaining_games: int = 60
    c_rate_margin_percentage_points: float = 1.0


class PromotionConfig(StrictModel):
    shadow_block_size: int = 30
    minimum_shadow_games: int = 100
    minimum_completed_blocks: int = 3
    aggregate_c_rate_improvement_percentage_points: float = 3.0
    minimum_improved_first_three_blocks: int = 2
    maximum_block_regression_percentage_points: float = 5.0
    sensitivity: SensitivityConfig


class ModelConfig(StrictModel):
    schema_version: str
    audit: AuditConfig
    simulation: SimulationConfig
    market: MarketConfig
    training: TrainingConfig
    sample_prior: SamplePriorConfig
    promotion: PromotionConfig


def load_config(path: Path) -> ModelConfig:
    """Load and validate a V2 model configuration file."""
    return ModelConfig.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
