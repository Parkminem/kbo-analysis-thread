"""Sample-aware lineup traffic and damage projections."""

from collections.abc import Mapping, Sequence
import math
from typing import Any

from .features import build_matchup_response


_PHASE_CONFIDENCE_CAPS = {
    "prelineup": 0.65,
    "confirmed": 0.85,
    "final": 0.95,
}
_RATE_FIELDS = (
    "obp",
    "bb_rate",
    "contact_rate",
    "slg",
    "iso",
    "xbh_rate",
    "hr_rate",
    "speed",
    "gdp_rate",
    "cs_rate",
    "runner_out_rate",
)
_DEFAULT_LEAGUE = {
    "obp": 0.330,
    "bb_rate": 0.085,
    "contact_rate": 0.740,
    "slg": 0.410,
    "iso": 0.160,
    "xbh_rate": 0.075,
    "hr_rate": 0.030,
    "speed": 0.500,
    "gdp_rate": 0.045,
    "cs_rate": 0.055,
    "runner_out_rate": 0.020,
    "response": 0.260,
    "run_conversion": 0.210,
}


def project_lineup(
    lineup: Sequence[Mapping[str, Any]],
    *,
    league: Mapping[str, Any] | None = None,
    prior_strength: float = 40.0,
    phase: str = "confirmed",
    confidence_cap: float | None = None,
) -> dict[str, Any]:
    """Aggregate a batting order into separate traffic and damage views.

    The function intentionally consumes the response-family contract from
    ``features`` and never exposes pitch or velocity as independent offense
    columns.  Full, top-six, and lower-third views all aggregate the same
    batter-level contributions.
    """
    if not lineup:
        raise ValueError("lineup must contain at least one batter")
    phase = _normalize_phase(phase)
    if phase not in _PHASE_CONFIDENCE_CAPS:
        raise ValueError("phase must be prelineup, confirmed, or final")
    if prior_strength <= 0 or not math.isfinite(float(prior_strength)):
        raise ValueError("prior_strength must be positive and finite")
    cap = _phase_confidence_cap(phase, confidence_cap)
    league_values = dict(_DEFAULT_LEAGUE)
    if league is not None:
        league_values.update(league)
    _validate_league(league_values)

    rows = sorted(lineup, key=_slot)
    slots = [_slot(row) for row in rows]
    if len(set(slots)) != len(slots):
        raise ValueError("lineup slots must be unique")

    batter_inputs = [
        _batter_inputs(row, league_values, prior_strength) for row in rows
    ]
    traffic_rates = [_traffic_rate(item, league_values) for item in batter_inputs]
    for index, item in enumerate(batter_inputs):
        item["traffic_rate"] = traffic_rates[index]
        item["adjacency"] = _adjacency_score(traffic_rates, index)
        item["damage_rate"] = _damage_rate(item, league_values)
        item["xbh_density"] = _density(
            item["xbh_rate"], item["response_effect"], item["adjacency"], 0.14
        )
        item["hr_density"] = _density(
            item["hr_rate"], item["response_effect"], item["adjacency"], 0.08
        )
        item["gdp_runner_drag"] = _runner_drag(item)
        item["conversion_rate"] = _conversion_rate(item)
        item["expected_traffic"] = item["expected_pa"] * item["traffic_rate"]
        item["expected_xbh"] = item["expected_pa"] * item["xbh_density"]
        item["expected_hr"] = item["expected_pa"] * item["hr_density"]
        item["expected_runs"] = (
            item["expected_traffic"] * item["conversion_rate"]
        )
        item["damage_contribution"] = item["expected_pa"] * item["damage_rate"]

    total_expected_pa = sum(item["expected_pa"] for item in batter_inputs)
    if total_expected_pa <= 0:
        raise ValueError("lineup expected PA must be positive")
    weights = {
        str(item["slot"]): item["expected_pa"] / total_expected_pa
        for item in batter_inputs
    }
    top_six_rows = [item for item in batter_inputs if item["slot"] <= 6]
    lower_third_rows = [item for item in batter_inputs if item["slot"] > 6]
    top_six = _lineup_view(top_six_rows)
    full = _lineup_view(batter_inputs)
    lower_third = _lineup_view(lower_third_rows)

    confidence = min(
        cap,
        sum(item["confidence"] * item["expected_pa"] for item in batter_inputs)
        / total_expected_pa,
    )
    missing_flags = [
        flag
        for item in batter_inputs
        for flag in item["missing_sample_flags"]
    ]
    contributions = [item["damage_contribution"] for item in batter_inputs]
    total_contribution = sum(contributions)
    ranked = sorted(contributions, reverse=True)
    top_two_share = (
        sum(ranked[:2]) / total_contribution if total_contribution else 0.0
    )
    damage_mean = full["damage_rate"]
    dispersion = sum(
        item["expected_pa"] * (item["damage_rate"] - damage_mean) ** 2
        for item in batter_inputs
    ) / total_expected_pa

    result = {
        "phase": phase,
        "confidence": confidence,
        "confidence_cap": cap,
        "missing_sample_flags": missing_flags,
        "expected_pa_weights": weights,
        "full_lineup": full,
        "top_six": top_six,
        "lower_third": lower_third,
        "lower_third_extension": lower_third,
        "team_run_components": {
            "expected_traffic": full["expected_traffic"],
            "expected_xbh": full["expected_xbh"],
            "expected_hr": full["expected_hr"],
            "gdp_runner_drag": full["gdp_runner_drag"],
            "expected_runs": full["expected_runs"],
        },
        "concentration": {
            "dispersion": dispersion,
            "damage_dispersion": dispersion,
            "top_two_contribution_share": top_two_share,
        },
        "batters": [_public_batter(item) for item in batter_inputs],
    }
    result["final_lineup_promotion_metrics"] = (
        {"eligible": True, "confidence": confidence}
        if phase == "final"
        else None
    )
    return result


aggregate_lineup_offense = project_lineup
project_offense = project_lineup


def _batter_inputs(
    row: Mapping[str, Any], league: Mapping[str, float], prior_strength: float
) -> dict[str, Any]:
    slot = _slot(row)
    expected_pa = row.get("expected_pa", max(2.8, 4.8 - 0.2 * (slot - 1)))
    if type(expected_pa) not in (int, float) or not math.isfinite(float(expected_pa)) or expected_pa <= 0:
        raise ValueError("expected_pa must be a positive finite number")
    values: dict[str, float] = {}
    missing: list[str] = []
    for field in _RATE_FIELDS:
        value = row.get(field)
        if value is None:
            value = league[field]
            missing.append(f"slot_{slot}:missing_{field}")
        _validate_rate(value, field)
        values[field] = float(value)
    response = build_matchup_response(
        row,
        league_rate=league["response"],
        prior_strength=prior_strength,
    )
    response_opportunities = sum(response["opportunities"].values())
    if response_opportunities <= 0:
        missing.append(f"slot_{slot}:missing_response_sample")
    response_effect = (
        response["adjusted"] - league["response"]
    ) * response["confidence"]
    return {
        "slot": slot,
        "expected_pa": float(expected_pa),
        **values,
        "response": response,
        "response_effect": response_effect,
        "missing_sample_flags": missing,
        "confidence": response["confidence"],
    }


def _traffic_rate(item: Mapping[str, Any], league: Mapping[str, float]) -> float:
    """Create traffic from reaching/contact/speed signals only."""
    contact_delta = item["contact_rate"] - league["contact_rate"]
    speed_delta = item["speed"] - league["speed"]
    response_traffic = 0.12 * item["response_effect"]
    return _bounded(
        item["obp"] + 0.08 * contact_delta + 0.04 * speed_delta + response_traffic
    )


def _damage_rate(item: Mapping[str, Any], league: Mapping[str, float]) -> float:
    """Create damage from power and response quality, after traffic exists."""
    power = (
        0.34 * item["slg"]
        + 0.32 * item["iso"]
        + 0.20 * item["xbh_rate"]
        + 0.14 * item["hr_rate"]
    )
    league_power = (
        0.34 * league["slg"]
        + 0.32 * league["iso"]
        + 0.20 * league["xbh_rate"]
        + 0.14 * league["hr_rate"]
    )
    return _bounded(
        league["run_conversion"]
        + power
        - league_power
        + 0.55 * item["response_effect"]
    )


def _conversion_rate(item: Mapping[str, Any]) -> float:
    """Apply sequencing and runner drag only after traffic and damage are set."""
    adjacency_lift = 1.0 + 0.16 * item["adjacency"]
    return _bounded(
        item["damage_rate"] * adjacency_lift * (1.0 - item["gdp_runner_drag"])
    )


def _runner_drag(item: Mapping[str, Any]) -> float:
    return _bounded(
        0.70 * item["gdp_rate"]
        + 0.20 * item["cs_rate"]
        + 0.10 * item["runner_out_rate"]
    )


def _density(base: float, response_effect: float, adjacency: float, response_weight: float) -> float:
    return _bounded(base + response_weight * response_effect + 0.006 * adjacency)


def _adjacency_score(traffic_rates: Sequence[float], index: int) -> float:
    neighbors = []
    if index:
        neighbors.append(traffic_rates[index - 1])
    if index + 1 < len(traffic_rates):
        neighbors.append(traffic_rates[index + 1])
    if not neighbors:
        return 0.0
    return sum(neighbors) / len(neighbors)


def _lineup_view(rows: Sequence[Mapping[str, Any]]) -> dict[str, float]:
    expected_pa = sum(item["expected_pa"] for item in rows)
    if expected_pa <= 0:
        return {
            "expected_pa": 0.0,
            "traffic_rate": 0.0,
            "expected_traffic": 0.0,
            "damage_rate": 0.0,
            "conversion_rate": 0.0,
            "xbh_density": 0.0,
            "hr_density": 0.0,
            "gdp_runner_drag": 0.0,
            "adjacency": 0.0,
            "expected_xbh": 0.0,
            "expected_hr": 0.0,
            "expected_runs": 0.0,
        }
    weighted = lambda field: sum(
        item["expected_pa"] * item[field] for item in rows
    ) / expected_pa
    return {
        "expected_pa": expected_pa,
        "traffic_rate": weighted("traffic_rate"),
        "expected_traffic": sum(item["expected_traffic"] for item in rows),
        "damage_rate": weighted("damage_rate"),
        "conversion_rate": sum(item["expected_traffic"] * item["conversion_rate"] for item in rows)
        / max(sum(item["expected_traffic"] for item in rows), 1e-12),
        "xbh_density": weighted("xbh_density"),
        "hr_density": weighted("hr_density"),
        "gdp_runner_drag": weighted("gdp_runner_drag"),
        "adjacency": weighted("adjacency"),
        "expected_xbh": sum(item["expected_xbh"] for item in rows),
        "expected_hr": sum(item["expected_hr"] for item in rows),
        "expected_runs": sum(item["expected_runs"] for item in rows),
    }


def _public_batter(item: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "slot": item["slot"],
        "expected_pa": item["expected_pa"],
        "traffic_rate": item["traffic_rate"],
        "damage_rate": item["damage_rate"],
        "conversion_rate": item["conversion_rate"],
        "xbh_density": item["xbh_density"],
        "hr_density": item["hr_density"],
        "gdp_runner_drag": item["gdp_runner_drag"],
        "adjacency": item["adjacency"],
        "expected_traffic": item["expected_traffic"],
        "expected_xbh": item["expected_xbh"],
        "expected_hr": item["expected_hr"],
        "expected_runs": item["expected_runs"],
        "matchup_response": item["response"],
        "confidence": item["confidence"],
        "missing_sample_flags": list(item["missing_sample_flags"]),
    }


def _phase_confidence_cap(phase: str, override: float | None) -> float:
    cap = _PHASE_CONFIDENCE_CAPS[phase] if override is None else override
    _validate_rate(cap, "confidence_cap")
    return float(cap)


def _normalize_phase(phase: Any) -> str:
    value = getattr(phase, "value", phase)
    normalized = str(value).strip().lower().replace("-", "")
    aliases = {
        "prelineup": "prelineup",
        "confirmed": "confirmed",
        "confirmedlineup": "confirmed",
        "final": "final",
    }
    if normalized not in aliases:
        raise ValueError("phase must be prelineup, confirmed, or final")
    return aliases[normalized]


def _validate_league(league: Mapping[str, Any]) -> None:
    for field in (*_RATE_FIELDS, "response", "run_conversion"):
        if field not in league:
            raise ValueError(f"league is missing {field}")
        _validate_rate(league[field], f"league {field}")


def _slot(row: Mapping[str, Any]) -> int:
    value = row.get("slot", row.get("lineup_slot"))
    if type(value) is not int or value <= 0:
        raise ValueError("lineup slot must be a positive integer")
    return value


def _validate_rate(value: Any, label: str) -> None:
    if type(value) not in (int, float) or not math.isfinite(float(value)) or not 0 <= float(value) <= 1:
        raise ValueError(f"{label} must be a finite rate between 0 and 1")


def _bounded(value: float) -> float:
    return max(0.0, min(1.0, float(value)))
