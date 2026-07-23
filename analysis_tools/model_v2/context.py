"""Pregame game-environment modifiers with explicit feature ownership."""

from __future__ import annotations

from datetime import datetime
import math
from typing import Any, Mapping

from pydantic import BaseModel, ConfigDict, Field, model_validator


STRONG_PICK_CAP = 0.85
_CLOSED_ROOF_STATES = frozenset({"closed", "indoor"})


class _FrozenModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, validate_default=True)


class DailyParkFactor(_FrozenModel):
    """Optional versioned park factors effective before first pitch."""

    version: str
    effective_at: datetime
    traffic_multiplier: float = 1.0
    xbh_multiplier: float = 1.0
    hr_multiplier: float = 1.0

    @model_validator(mode="before")
    @classmethod
    def accept_effective_date_alias(cls, value: Any) -> Any:
        if not isinstance(value, Mapping):
            return value
        normalized = dict(value)
        if "effective_at" not in normalized and "effective_date" in normalized:
            normalized["effective_at"] = normalized.pop("effective_date")
        return normalized

    @model_validator(mode="after")
    def validate_values(self) -> "DailyParkFactor":
        if not self.version.strip():
            raise ValueError("park factor version must not be blank")
        for name in ("traffic_multiplier", "xbh_multiplier", "hr_multiplier"):
            value = getattr(self, name)
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be positive and finite")
        return self


class WeatherObservation(_FrozenModel):
    temperature_c: float | None = None
    wind_speed_kph: float | None = None
    wind_direction_degrees: float | None = None
    humidity_pct: float | None = None
    precipitation_mm: float | None = None

    @model_validator(mode="after")
    def validate_values(self) -> "WeatherObservation":
        for name in (
            "temperature_c",
            "wind_speed_kph",
            "wind_direction_degrees",
            "humidity_pct",
            "precipitation_mm",
        ):
            value = getattr(self, name)
            if value is not None and not math.isfinite(value):
                raise ValueError(f"{name} must be finite")
        if self.wind_speed_kph is not None and self.wind_speed_kph < 0:
            raise ValueError("wind_speed_kph must not be negative")
        if self.precipitation_mm is not None and self.precipitation_mm < 0:
            raise ValueError("precipitation_mm must not be negative")
        return self


class GameContextInput(_FrozenModel):
    """Validated, pre-first-pitch context evidence for one game."""

    venue_id: str
    roof_state: str = "unknown"
    first_pitch: datetime
    park_factor: DailyParkFactor | None = None
    weather: WeatherObservation | None = None
    defense_estimate: float | None = None
    catcher_control_estimate: float | None = None
    source_timestamps: dict[str, datetime] = Field(default_factory=dict)
    source_hashes: tuple[str, ...] = ()

    @model_validator(mode="before")
    @classmethod
    def normalize_legacy_flat_fields(cls, value: Any) -> Any:
        if not isinstance(value, Mapping):
            return value
        normalized = dict(value)
        if "first_pitch" not in normalized and "scheduled_first_pitch" in normalized:
            normalized["first_pitch"] = normalized.pop("scheduled_first_pitch")
        if "venue_id" not in normalized and "venue" in normalized:
            normalized["venue_id"] = normalized.pop("venue")
        if "park_factor" not in normalized:
            park_fields = {
                "version": normalized.pop("park_factor_version", None),
                "effective_at": normalized.pop("park_factor_effective_at", None),
                "traffic_multiplier": normalized.pop("park_traffic_multiplier", 1.0),
                "xbh_multiplier": normalized.pop("park_xbh_multiplier", 1.0),
                "hr_multiplier": normalized.pop("park_hr_multiplier", 1.0),
            }
            if park_fields["version"] is not None or park_fields["effective_at"] is not None:
                normalized["park_factor"] = park_fields
        if "weather" not in normalized:
            weather_fields = {
                name: normalized.pop(name, None)
                for name in (
                    "temperature_c",
                    "wind_speed_kph",
                    "wind_direction_degrees",
                    "humidity_pct",
                    "precipitation_mm",
                )
            }
            if any(item is not None for item in weather_fields.values()):
                normalized["weather"] = weather_fields
        return normalized

    @model_validator(mode="after")
    def validate_causal_timestamps(self) -> "GameContextInput":
        if not self.venue_id.strip():
            raise ValueError("venue_id must not be blank")
        roof = self.roof_state.strip().lower().replace(" ", "_")
        if roof not in {"open", "closed", "indoor", "retractable", "unknown"}:
            raise ValueError("roof_state is not recognized")
        if self.first_pitch.tzinfo is None or self.first_pitch.utcoffset() is None:
            raise ValueError("first_pitch must be timezone-aware")
        if self.park_factor is not None:
            if (
                self.park_factor.effective_at.tzinfo is None
                or self.park_factor.effective_at.utcoffset() is None
            ):
                raise ValueError("park factor effective_at must be timezone-aware")
            if self.park_factor.effective_at >= self.first_pitch:
                raise ValueError("park factor must be effective before first pitch")
        for name, timestamp in self.source_timestamps.items():
            if timestamp.tzinfo is None or timestamp.utcoffset() is None:
                raise ValueError(f"source timestamp {name!r} must be timezone-aware")
            if timestamp >= self.first_pitch:
                raise ValueError(f"source timestamp {name!r} must be before first pitch")
        for name in ("defense_estimate", "catcher_control_estimate"):
            value = getattr(self, name)
            if value is not None and (not math.isfinite(value) or not -1.0 <= value <= 1.0):
                raise ValueError(f"{name} must be finite and within [-1, 1]")
        return self


class GameContextProjection(_FrozenModel):
    traffic_multiplier: float
    xbh_multiplier: float
    hr_multiplier: float
    runner_conversion_modifier: float
    runner_conversion_multiplier: float
    pitch_response_multiplier: float
    uncertainty: float
    uncertainty_flags: tuple[str, ...]
    confidence: float
    strong_pick_cap: float
    park_factor_version: str | None = None
    roof_state: str

    def __getitem__(self, key: str) -> Any:
        return getattr(self, key)

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="python")


def project_game_context(
    context: GameContextInput | Mapping[str, Any],
    *,
    base_confidence: float = 0.0,
    strong_pick_cap: float = STRONG_PICK_CAP,
) -> GameContextProjection:
    """Project context into conversion modifiers owned by this module."""

    if not isinstance(context, GameContextInput):
        context = GameContextInput.model_validate(context)
    if not math.isfinite(base_confidence) or not 0.0 <= base_confidence <= 1.0:
        raise ValueError("base_confidence must be within [0, 1]")
    if not math.isfinite(strong_pick_cap) or not 0.0 < strong_pick_cap <= 1.0:
        raise ValueError("strong_pick_cap must be within (0, 1]")

    flags: list[str] = []
    park = context.park_factor
    if park is None:
        flags.append("missing_context")
        traffic = xbh = hr = 1.0
    else:
        traffic = park.traffic_multiplier
        xbh = park.xbh_multiplier
        hr = park.hr_multiplier

    weather = context.weather
    closed_roof = context.roof_state.strip().lower().replace(" ", "_") in _CLOSED_ROOF_STATES
    if weather is None and not closed_roof:
        if "missing_context" not in flags:
            flags.append("missing_context")
        weather_delta = 0.0
    elif closed_roof:
        weather_delta = 0.0
    else:
        weather_delta = _weather_delta(weather)
        xbh *= 1.0 + 0.8 * weather_delta
        hr *= 1.0 + 1.2 * weather_delta

    # These estimates belong to conversion and runner advancement. They do not
    # alter traffic opportunity or the batter's pitch-response family.
    defense = context.defense_estimate or 0.0
    catcher = context.catcher_control_estimate or 0.0
    runner_modifier = max(-0.5, min(0.5, -0.20 * defense - 0.25 * catcher))
    uncertainty = 0.04
    if park is None:
        uncertainty += 0.12
    if weather is None and not closed_roof:
        uncertainty += 0.12
    if context.defense_estimate is None:
        uncertainty += 0.05
        flags.append("missing_defense")
    if context.catcher_control_estimate is None:
        uncertainty += 0.05
        flags.append("missing_catcher")

    return GameContextProjection(
        traffic_multiplier=_clamp(traffic),
        xbh_multiplier=_clamp(xbh),
        hr_multiplier=_clamp(hr),
        runner_conversion_modifier=runner_modifier,
        runner_conversion_multiplier=_clamp(1.0 + runner_modifier),
        pitch_response_multiplier=1.0,
        uncertainty=min(1.0, uncertainty),
        uncertainty_flags=tuple(dict.fromkeys(flags)),
        confidence=min(strong_pick_cap, base_confidence),
        strong_pick_cap=strong_pick_cap,
        park_factor_version=park.version if park is not None else None,
        roof_state=context.roof_state.strip().lower().replace(" ", "_"),
    )


def _weather_delta(weather: WeatherObservation) -> float:
    wind = weather.wind_speed_kph or 0.0
    precipitation = min(10.0, weather.precipitation_mm or 0.0)
    temperature = weather.temperature_c if weather.temperature_c is not None else 20.0
    humidity = max(0.0, (weather.humidity_pct or 50.0) - 70.0)
    delta = (
        0.001 * wind
        - 0.008 * precipitation
        + 0.002 * (temperature - 20.0)
        - 0.0005 * humidity
    )
    return max(-0.35, min(0.35, delta))


def _clamp(value: float) -> float:
    return max(0.5, min(1.5, value))


build_game_context = project_game_context
project_context = project_game_context


__all__ = [
    "DailyParkFactor",
    "GameContextInput",
    "GameContextProjection",
    "STRONG_PICK_CAP",
    "WeatherObservation",
    "build_game_context",
    "project_context",
    "project_game_context",
]
