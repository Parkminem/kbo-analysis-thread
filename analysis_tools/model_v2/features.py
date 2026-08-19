"""Sample-aware baseball feature helpers for the KBO V2 pipeline."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
import math
from typing import Any


@dataclass(frozen=True)
class ShrunkRate:
    adjusted: float
    opportunities: int
    confidence: float
    source: str


def shrink_rate(
    *,
    observed: float | None,
    opportunities: int | None,
    league_rate: float,
    prior_strength: float,
) -> ShrunkRate:
    """Shrink an observed rate toward a league prior using its real sample size."""
    _validate_rate(league_rate, "league_rate")
    if prior_strength <= 0 or not math.isfinite(float(prior_strength)):
        raise ValueError("prior_strength must be positive and finite")
    if observed is None or opportunities is None or opportunities <= 0:
        return ShrunkRate(league_rate, 0, 0.0, "league_prior")
    if type(opportunities) is not int:
        raise TypeError("opportunities must be an integer or None")
    _validate_rate(observed, "observed")
    adjusted = (opportunities * observed + prior_strength * league_rate) / (
        opportunities + prior_strength
    )
    confidence = opportunities / (opportunities + prior_strength)
    return ShrunkRate(adjusted, opportunities, confidence, "observed")


def normalize_visual_responses(row: Mapping[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Normalize complete Visual Baseball response arrays without dropping labels."""
    if not isinstance(row, Mapping):
        raise TypeError("Visual Baseball row must be a mapping")
    return {
        "pitch_responses": _normalize_response_array(
            _first_present(row, "pitch_responses", "stuffStats"),
            label_keys=("pitch_type", "label", "stuff"),
            opportunity_keys=("opportunities", "total"),
            output_label="pitch_type",
        ),
        "velocity_responses": _normalize_response_array(
            _first_present(row, "velocity_responses", "velocityAvg"),
            label_keys=("velocity_band", "label", "band"),
            opportunity_keys=("opportunities", "abs"),
            output_label="velocity_band",
        ),
    }


def build_matchup_response(
    row: Mapping[str, Any], *, league_rate: float, prior_strength: float
) -> dict[str, Any]:
    """Build one correlated response family from pitch and velocity components."""
    normalized = normalize_visual_responses(row)
    pitch = _shrink_response_group(
        normalized["pitch_responses"], "pitch_type", league_rate, prior_strength
    )
    velocity = _shrink_response_group(
        normalized["velocity_responses"], "velocity_band", league_rate, prior_strength
    )
    components = [pitch, velocity]
    available = [item for item in components if item["opportunities"] > 0]
    if not available:
        adjusted = league_rate
        confidence = 0.0
        source = "league_prior"
    else:
        total_confidence = sum(item["confidence"] for item in available)
        adjusted = sum(item["adjusted"] * item["confidence"] for item in available) / total_confidence
        confidence = total_confidence / len(available)
        source = "observed"
    return {
        "family": "matchup_response",
        "adjusted": adjusted,
        "confidence": confidence,
        "source": source,
        "opportunities": {
            "pitch": pitch["opportunities"],
            "velocity": velocity["opportunities"],
        },
        "pitch": pitch["rates"],
        "velocity": velocity["rates"],
    }


def canonical_recency_label(label: str) -> str:
    """Canonicalize named recency windows shared by feature and live inputs."""
    if not isinstance(label, str):
        raise TypeError("recency window labels must be strings")
    normalized = label.lower().replace("-", "").replace("_", "").replace(" ", "")
    aliases = {
        "threeday": 3,
        "threedays": 3,
        "week": 7,
        "weekly": 7,
        "month": 30,
        "monthly": 30,
    }
    days = aliases.get(normalized)
    if days is None:
        for suffix in ("days", "day", "d"):
            if normalized.endswith(suffix):
                digits = normalized[: -len(suffix)]
                days = int(digits) if digits.isdigit() else None
                break
    return f"{days}day" if days is not None else label


def build_recency_features(
    *,
    season: Mapping[str, Any] | float,
    windows: Mapping[str, Mapping[str, Any]],
    half_life_days: float,
    minimum_opportunities: int,
) -> dict[str, Any]:
    """Collapse overlapping season windows into one baseline and one EWMA residual."""
    if half_life_days <= 0 or not math.isfinite(float(half_life_days)):
        raise ValueError("half_life_days must be positive and finite")
    if minimum_opportunities <= 0:
        raise ValueError("minimum_opportunities must be positive")
    season_rate, season_opportunities = _rate_and_opportunities(season, "season")
    modeled: list[tuple[float, int, float]] = []
    descriptive_3day: dict[str, Any] | None = None
    eligible_3day: tuple[float, int, float] | None = None
    seen_labels: set[str] = set()
    for label, raw in windows.items():
        canonical_label = canonical_recency_label(label)
        if canonical_label in seen_labels:
            raise ValueError("recency window labels must be unique")
        seen_labels.add(canonical_label)
        rate, opportunities = _rate_and_opportunities(raw, label)
        days_ago = _days_ago(canonical_label, raw)
        if canonical_label == "3day":
            sample_eligible = opportunities >= minimum_opportunities
            descriptive_3day = {
                "rate": rate,
                "opportunities": opportunities,
                "model_eligible": sample_eligible,
            }
            if sample_eligible:
                decay = math.exp(-math.log(2.0) * days_ago / half_life_days)
                eligible_3day = (rate, opportunities, decay)
            continue
        decay = math.exp(-math.log(2.0) * days_ago / half_life_days)
        modeled.append((rate, opportunities, decay))

    non_three_day_weight = sum(
        opportunities * decay for _, opportunities, decay in modeled
    )
    non_three_day_rate = (
        sum(rate * opportunities * decay for rate, opportunities, decay in modeled)
        / non_three_day_weight
        if non_three_day_weight
        else None
    )
    three_day_cold_suppressed = bool(
        eligible_3day
        and eligible_3day[0] < season_rate
        and (
            non_three_day_rate is None
            or non_three_day_rate >= season_rate
            or math.isclose(
                non_three_day_rate,
                season_rate,
                rel_tol=1e-12,
                abs_tol=1e-15,
            )
        )
    )
    three_day_sample_eligible = eligible_3day is not None
    three_day_model_eligible = (
        three_day_sample_eligible and not three_day_cold_suppressed
    )
    if descriptive_3day is not None:
        descriptive_3day["model_eligible"] = three_day_model_eligible
    if three_day_model_eligible:
        modeled.append(eligible_3day)

    weighted_opportunities = sum(opportunities * decay for _, opportunities, decay in modeled)
    if weighted_opportunities:
        recent_rate = sum(rate * opportunities * decay for rate, opportunities, decay in modeled) / weighted_opportunities
        residual = recent_rate - season_rate
        uncertainty = 1.0 / math.sqrt(weighted_opportunities)
        opportunities = int(round(sum(opportunities for _, opportunities, _ in modeled)))
    else:
        residual = 0.0
        uncertainty = 1.0 / math.sqrt(season_opportunities) if season_opportunities else 1.0
        opportunities = 0
    return {
        "season_baseline": season_rate,
        "ewma_residual": residual,
        "opportunities": opportunities,
        "uncertainty": uncertainty,
        "three_day_descriptive": descriptive_3day,
        "three_day_sample_eligible": three_day_sample_eligible,
        "three_day_model_eligible": three_day_model_eligible,
        "three_day_cold_suppressed": three_day_cold_suppressed,
    }


def build_lineup_features(
    lineup: Sequence[Mapping[str, Any]], *, league_rate: float, prior_strength: float
) -> dict[str, Any]:
    """Build one expected-PA lineup estimate and report-only concentration views."""
    if not lineup:
        raise ValueError("lineup must contain at least one batter")
    rows = sorted(lineup, key=lambda row: _slot(row))
    slots = [_slot(row) for row in rows]
    if len(set(slots)) != len(slots):
        raise ValueError("lineup slots must be unique")
    expected_pa = [_expected_pa(row, slot) for row, slot in zip(rows, slots)]
    total_expected_pa = sum(expected_pa)
    if total_expected_pa <= 0:
        raise ValueError("lineup expected PA must be positive")

    batter_features: list[dict[str, Any]] = []
    for row, slot, pa in zip(rows, slots, expected_pa):
        matchup = build_matchup_response(
            row, league_rate=league_rate, prior_strength=prior_strength
        )
        traffic_rate = _optional_rate(row.get("traffic_rate"), league_rate)
        damage_rate = _optional_rate(row.get("damage_rate"), league_rate)
        batter_features.append(
            {
                "slot": slot,
                "expected_pa": pa,
                "traffic_rate": traffic_rate,
                "damage_rate": damage_rate,
                "matchup_response": matchup,
            }
        )

    weights = {str(item["slot"]): item["expected_pa"] / total_expected_pa for item in batter_features}
    full = _lineup_view(batter_features, total_expected_pa)
    top_six_rows = [item for item in batter_features if item["slot"] <= 6]
    top_six = _lineup_view(top_six_rows, sum(item["expected_pa"] for item in top_six_rows))
    contribution_values = [item["expected_pa"] * item["traffic_rate"] for item in batter_features]
    weighted_mean = sum(contribution_values) / total_expected_pa
    dispersion = sum(
        item["expected_pa"] * (item["traffic_rate"] - weighted_mean) ** 2
        for item in batter_features
    ) / total_expected_pa
    ranked_contributions = sorted(contribution_values, reverse=True)
    total_contribution = sum(contribution_values)
    top_two_share = (
        sum(ranked_contributions[:2]) / total_contribution if total_contribution else 0.0
    )
    return {
        "expected_pa_weights": weights,
        "full_lineup": full,
        "top_six": top_six,
        "concentration": {
            "dispersion": dispersion,
            "top_two_contribution_share": top_two_share,
        },
        "batters": batter_features,
    }


def _normalize_response_array(
    value: Any,
    *,
    label_keys: tuple[str, ...],
    opportunity_keys: tuple[str, ...],
    output_label: str,
) -> list[dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError("response arrays must be lists")
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, Mapping):
            raise ValueError("response rows must be mappings")
        label = _first_present(item, *label_keys)
        if not isinstance(label, str) or not label.strip():
            raise ValueError("response label must be a non-empty string")
        label = label.strip()
        if label in seen:
            raise ValueError("duplicate response label")
        opportunities = _first_present(item, *opportunity_keys)
        if type(opportunities) is not int or opportunities < 0:
            raise ValueError("response opportunities must be a nonnegative integer")
        avg = _first_present(item, "avg", "average", "AVG")
        if type(avg) not in (int, float) or not math.isfinite(float(avg)) or not 0 <= float(avg) <= 1:
            raise ValueError("response AVG must be between 0 and 1")
        result.append({output_label: label, "avg": float(avg), "opportunities": opportunities})
        seen.add(label)
    return result


def _shrink_response_group(
    responses: list[dict[str, Any]],
    label_key: str,
    league_rate: float,
    prior_strength: float,
) -> dict[str, Any]:
    rates: dict[str, dict[str, Any]] = {}
    for response in responses:
        shrunk = shrink_rate(
            observed=response["avg"],
            opportunities=response["opportunities"],
            league_rate=league_rate,
            prior_strength=prior_strength,
        )
        rates[response[label_key]] = {
            "observed": response["avg"],
            "adjusted": shrunk.adjusted,
            "opportunities": shrunk.opportunities,
            "confidence": shrunk.confidence,
            "source": shrunk.source,
        }
    opportunities = sum(item["opportunities"] for item in responses)
    if opportunities:
        adjusted = sum(item["avg"] * item["opportunities"] for item in responses) / opportunities
        confidence = opportunities / (opportunities + prior_strength)
    else:
        adjusted = league_rate
        confidence = 0.0
    return {"adjusted": adjusted, "confidence": confidence, "opportunities": opportunities, "rates": rates}


def _lineup_view(rows: list[dict[str, Any]], expected_pa: float) -> dict[str, Any]:
    if expected_pa <= 0:
        return {"expected_pa": 0.0, "traffic_rate": 0.0, "damage_rate": 0.0, "matchup_response": 0.0}
    weights = [row["expected_pa"] / expected_pa for row in rows]
    return {
        "expected_pa": expected_pa,
        "traffic_rate": sum(weight * row["traffic_rate"] for weight, row in zip(weights, rows)),
        "damage_rate": sum(weight * row["damage_rate"] for weight, row in zip(weights, rows)),
        "matchup_response": sum(weight * row["matchup_response"]["adjusted"] for weight, row in zip(weights, rows)),
    }


def _rate_and_opportunities(raw: Mapping[str, Any] | float, label: str) -> tuple[float, int]:
    if isinstance(raw, Mapping):
        rate = _first_present(raw, "rate", "avg", "observed")
        opportunities = _first_present(raw, "opportunities", "n", "sample")
    else:
        rate = raw
        opportunities = 0
    _validate_rate(rate, f"{label} rate")
    if type(opportunities) is not int or opportunities < 0:
        raise ValueError(f"{label} opportunities must be a nonnegative integer")
    return float(rate), opportunities


def _days_ago(label: str, raw: Mapping[str, Any]) -> float:
    explicit = raw.get("days_ago")
    if explicit is not None:
        return max(0.0, float(explicit))
    digits = "".join(character for character in label if character.isdigit())
    return float(digits or 0)


def _expected_pa(row: Mapping[str, Any], slot: int) -> float:
    value = row.get("expected_pa", 10 - slot)
    if type(value) not in (int, float) or not math.isfinite(float(value)) or value <= 0:
        raise ValueError("expected_pa must be a positive finite number")
    return float(value)


def _optional_rate(value: Any, default: float) -> float:
    if value is None:
        return default
    _validate_rate(value, "lineup rate")
    return float(value)


def _slot(row: Mapping[str, Any]) -> int:
    value = row.get("slot", row.get("lineup_slot"))
    if type(value) is not int or value <= 0:
        raise ValueError("lineup slot must be a positive integer")
    return value


def _first_present(row: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in row:
            return row[key]
    return None


def _validate_rate(value: Any, label: str) -> None:
    if type(value) not in (int, float) or not math.isfinite(float(value)) or not 0 <= float(value) <= 1:
        raise ValueError(f"{label} must be a finite rate between 0 and 1")
