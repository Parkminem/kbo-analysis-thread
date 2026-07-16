"""Declared non-market comparators for the KBO V2 evaluation.

The baseline deliberately has a smaller input contract than a V2 projection:
season-to-date scoring and allowance rates plus a frozen environment factor.
It uses the same independent-Poisson score family for all derived outcomes.
"""

from __future__ import annotations

from collections.abc import Mapping
import math
from typing import Any


FIXED_SCORE_FAMILY = "independent-poisson-v1"
_MAX_RUNS = 24
_REQUIRED = (
    "home_scoring",
    "home_allowance",
    "away_scoring",
    "away_allowance",
)


def baseline_run_means(game: Mapping[str, Any]) -> dict[str, float]:
    """Return run means from rates frozen before the evaluated game.

    The environment adjustment is a training artifact input.  No same-day,
    lineup, pitcher, bullpen, or market value is read from ``game``.
    """

    inputs = _baseline_inputs(game)
    for name in _REQUIRED:
        if not _finite_number(inputs.get(name)):
            raise ValueError(f"baseline input is missing or invalid: {name}")
    home_factor = _finite_number(inputs.get("home_environment_adjustment", 1.0))
    away_factor = _finite_number(inputs.get("away_environment_adjustment", 1.0))
    if home_factor is None or away_factor is None or home_factor <= 0 or away_factor <= 0:
        raise ValueError("baseline environment adjustments must be positive")
    return {
        "home": _round(
            ((float(inputs["home_scoring"]) + float(inputs["away_allowance"])) / 2.0)
            * home_factor
        ),
        "away": _round(
            ((float(inputs["away_scoring"]) + float(inputs["home_allowance"])) / 2.0)
            * away_factor
        ),
    }


def poisson_score_distribution(mean: float, *, max_runs: int = _MAX_RUNS) -> dict[str, float]:
    """Return a bounded Poisson PMF with its tail folded into ``max_runs``."""

    if not math.isfinite(mean) or mean < 0:
        raise ValueError("Poisson mean must be finite and non-negative")
    if max_runs < 1:
        raise ValueError("max_runs must be positive")
    probabilities = {
        str(run): math.exp(-mean) * mean**run / math.factorial(run)
        for run in range(max_runs)
    }
    probabilities[str(max_runs)] = max(0.0, 1.0 - sum(probabilities.values()))
    return {key: _round(value, places=12) for key, value in probabilities.items()}


def build_non_market_baseline(game: Mapping[str, Any]) -> dict[str, Any]:
    """Build the complete baseline without copying unrelated input fields."""

    means = baseline_run_means(game)
    home_distribution = poisson_score_distribution(means["home"])
    away_distribution = poisson_score_distribution(means["away"])
    probabilities = _win_probabilities(home_distribution, away_distribution)
    total_distribution = _total_distribution(home_distribution, away_distribution)
    return {
        "score_family": FIXED_SCORE_FAMILY,
        "run_means": means,
        "win_probabilities": probabilities,
        "total_distribution": total_distribution,
    }


def build_run_baseline(game: Mapping[str, Any]) -> dict[str, Any]:
    """Compatibility name for callers that only need the baseline projection."""

    return build_non_market_baseline(game)


def build_win_baseline(game: Mapping[str, Any]) -> dict[str, Any]:
    """Compatibility name for callers comparing only the win distribution."""

    return build_non_market_baseline(game)


def baseline_win_probabilities(game: Mapping[str, Any]) -> dict[str, float]:
    """Return only the win probabilities from the fixed baseline family."""

    return build_non_market_baseline(game)["win_probabilities"]


def _baseline_inputs(game: Mapping[str, Any]) -> Mapping[str, Any]:
    if not isinstance(game, Mapping):
        raise TypeError("baseline game must be a mapping")
    inputs = game.get("baseline_inputs", game)
    if not isinstance(inputs, Mapping):
        raise ValueError("baseline_inputs must be a mapping")
    return inputs


def _win_probabilities(
    home: Mapping[str, float], away: Mapping[str, float]
) -> dict[str, float]:
    home_win = 0.0
    away_win = 0.0
    tie = 0.0
    for home_score, home_probability in home.items():
        for away_score, away_probability in away.items():
            probability = home_probability * away_probability
            if int(home_score) > int(away_score):
                home_win += probability
            elif int(home_score) < int(away_score):
                away_win += probability
            else:
                tie += probability
    total = home_win + away_win + tie
    return {
        "home": _round(home_win / total),
        "away": _round(away_win / total),
        "tie": _round(tie / total),
    }


def _total_distribution(
    home: Mapping[str, float], away: Mapping[str, float]
) -> dict[str, float]:
    totals: dict[int, float] = {}
    for home_score, home_probability in home.items():
        for away_score, away_probability in away.items():
            total = int(home_score) + int(away_score)
            totals[total] = totals.get(total, 0.0) + home_probability * away_probability
    normalizer = sum(totals.values())
    return {str(total): _round(value / normalizer) for total, value in sorted(totals.items())}


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def _round(value: float, places: int = 6) -> float:
    return round(float(value), places)


__all__ = [
    "FIXED_SCORE_FAMILY",
    "baseline_run_means",
    "baseline_win_probabilities",
    "build_non_market_baseline",
    "build_run_baseline",
    "build_win_baseline",
    "poisson_score_distribution",
]
