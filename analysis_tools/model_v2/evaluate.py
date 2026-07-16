"""Denominator-aware, non-market evaluation for KBO model artifacts."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
import json
from pathlib import Path
from typing import Any

from analysis_tools.model_v2.baselines import build_non_market_baseline


CALIBRATION_EDGES = tuple(index / 10 for index in range(11))


def mean_absolute_error(predicted: Sequence[float], actual: Sequence[float]) -> float:
    """Return scalar MAE for two equally sized numeric sequences."""

    pairs = _pairs(predicted, actual)
    if not pairs:
        raise ValueError("MAE requires at least one pair")
    return sum(abs(one - two) for one, two in pairs) / len(pairs)


def brier_score(predicted: Sequence[float], actual: Sequence[float]) -> float:
    """Return scalar binary Brier score for two equally sized sequences."""

    pairs = _pairs(predicted, actual)
    if not pairs:
        raise ValueError("Brier score requires at least one pair")
    return sum((one - two) ** 2 for one, two in pairs) / len(pairs)


def metric_result(
    value: float | None,
    *,
    eligible_n: int,
    excluded_n: int,
    reasons: Mapping[str, int] | Iterable[str] = (),
) -> dict[str, Any]:
    """Create the shared metric contract used by every aggregate."""

    if isinstance(reasons, Mapping):
        normalized = dict(sorted(reasons.items()))
    else:
        normalized = dict(sorted(Counter(reasons).items()))
    return {
        "value": None if value is None else round(float(value), 6),
        "eligible_n": int(eligible_n),
        "excluded_n": int(excluded_n),
        "reasons": normalized,
    }


def calibration_buckets(
    probabilities: Sequence[float], outcomes: Sequence[int | bool]
) -> list[dict[str, Any]]:
    """Bucket probabilities using fixed decile edges, including 1.0."""

    pairs = _pairs(probabilities, outcomes)
    buckets: list[dict[str, Any]] = []
    for index in range(10):
        lower = CALIBRATION_EDGES[index]
        upper = CALIBRATION_EDGES[index + 1]
        selected = [
            (probability, int(bool(outcome)))
            for probability, outcome in pairs
            if lower <= probability <= upper
            and (probability < upper or index == 9)
        ]
        buckets.append({
            "lower": lower,
            "upper": upper,
            "predicted_mean": (
                round(sum(probability for probability, _ in selected) / len(selected), 6)
                if selected else None
            ),
            "observed_rate": (
                round(sum(outcome for _, outcome in selected) / len(selected), 6)
                if selected else None
            ),
            "eligible_n": len(selected),
        })
    return buckets


def load_evaluation_games(path: str | Path) -> list[dict[str, Any]]:
    """Read the compact JSONL evaluation contract."""

    records: list[dict[str, Any]] = []
    with Path(path).open(encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, 1):
            if not line.strip():
                continue
            value = json.loads(line)
            if not isinstance(value, dict):
                raise ValueError(f"evaluation line {line_number} must be an object")
            records.append(value)
    return records


def evaluate_games(games: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Evaluate V2 and eligible V1 fields without fabricating missing values."""

    records = [game for game in games]
    scored = [game for game in records if game.get("status", "scored") == "scored"]
    excluded = [game for game in records if game.get("status") == "excluded"]
    denominators = {
        "candidate_n": len(records),
        "scored_n": len(scored),
        "excluded_n": len(excluded),
    }
    metrics: dict[str, dict[str, Any]] = {}
    metrics["v2_run_mae"] = _game_metric(
        scored,
        lambda game: _v2_runs(game),
        lambda values: mean_absolute_error(values[0], values[1]),
        len(excluded),
    )
    metrics["v2_starter_ip_mae"] = _game_metric(
        scored,
        lambda game: _paired_values(game, "v2_starter_ip", "starter_ip"),
        lambda values: mean_absolute_error(values[0], values[1]),
        len(excluded),
    )
    metrics["v2_starter_runs_mae"] = _game_metric(
        scored,
        lambda game: _paired_values(game, "v2_starter_runs", "starter_runs"),
        lambda values: mean_absolute_error(values[0], values[1]),
        len(excluded),
    )
    metrics["v2_total_mae"] = _game_metric(
        scored,
        lambda game: _total_values(game, "v2"),
        lambda values: mean_absolute_error(values[0], values[1]),
        len(excluded),
    )
    metrics["v2_win_brier"] = _game_metric(
        scored,
        lambda game: _win_values(game, "v2"),
        lambda values: _multiclass_brier_mean(values[0], values[1]),
        len(excluded),
        eligible_divisor=3,
    )
    metrics["v2_uo_brier"] = _game_metric(
        scored,
        lambda game: _uo_values(game, "v2"),
        lambda values: brier_score(values[0], values[1]),
        len(excluded),
    )
    metrics["v1_uo_brier"] = _game_metric(
        scored,
        lambda game: _uo_values(game, "v1"),
        lambda values: brier_score(values[0], values[1]),
        len(excluded),
    )
    metrics["baseline_run_mae"] = _game_metric(
        scored,
        _baseline_runs,
        lambda values: mean_absolute_error(values[0], values[1]),
        len(excluded),
    )
    metrics["baseline_total_mae"] = _game_metric(
        scored,
        _baseline_total,
        lambda values: mean_absolute_error(values[0], values[1]),
        len(excluded),
    )
    metrics["baseline_win_brier"] = _game_metric(
        scored,
        _baseline_win,
        lambda values: _multiclass_brier_mean(values[0], values[1]),
        len(excluded),
        eligible_divisor=3,
    )
    metrics["v1_score_mae"] = _game_metric(
        scored,
        _v1_score_values,
        lambda values: mean_absolute_error(values[0], values[1]),
        len(excluded),
    )
    metrics["v1_win_brier"] = _game_metric(
        scored,
        _v1_win_values,
        lambda values: brier_score(values[0], values[1]),
        len(excluded),
    )
    metrics["first_five_full_game_transfer_mae"] = _game_metric(
        scored,
        _transfer_values,
        lambda values: mean_absolute_error(values[0], values[1]),
        len(excluded),
    )
    metrics["correct_total_wrong_source"] = _correct_total_wrong_source(scored, len(excluded))
    excluded_reasons = Counter(
        reason
        for game in excluded
        for reason in game.get("exclusion_reasons", [_reason(game)])
    )
    for metric in metrics.values():
        for reason, count in excluded_reasons.items():
            metric["reasons"][reason] = metric["reasons"].get(reason, 0) + count
        metric["reasons"] = dict(sorted(metric["reasons"].items()))

    v2_win_calibration = _calibration_metric(scored, _win_values, len(excluded))
    v2_uo_calibration = _calibration_metric(scored, _uo_values, len(excluded))
    for calibration in (v2_win_calibration, v2_uo_calibration):
        for reason, count in excluded_reasons.items():
            calibration["reasons"][reason] = calibration["reasons"].get(reason, 0) + count
        calibration["reasons"] = dict(sorted(calibration["reasons"].items()))
    market_results = _market_results(records)
    return {
        "denominators": denominators,
        "metrics": metrics,
        "calibration": {
            "v2_win": v2_win_calibration,
            "v2_uo": v2_uo_calibration,
        },
        "script_distribution": dict(sorted(Counter(
            game.get("v2", {}).get("script_grade")
            for game in scored
            if game.get("v2", {}).get("script_grade")
        ).items())),
        "market_results": market_results,
        "game_results": [
            {
                "game_id": game.get("game_id"),
                "script_grade": game.get("v2", {}).get("script_grade"),
                "market_hit": game.get("market", {}).get("total_hit"),
            }
            for game in records
        ],
    }


def evaluate_predictions(games: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Compatibility alias used by report and CLI callers."""

    return evaluate_games(games)


def evaluate_jsonl(path: str | Path) -> dict[str, Any]:
    """Load and evaluate one JSONL publication."""

    return evaluate_games(load_evaluation_games(path))


def segment_transfer_error(
    predicted_full: float,
    predicted_first_five: float,
    actual_full: float,
    actual_first_five: float,
) -> float:
    """Return absolute error in the first-five-to-full-game run transfer."""

    return abs(
        (float(predicted_full) - float(predicted_first_five))
        - (float(actual_full) - float(actual_first_five))
    )


def _game_metric(
    games: Sequence[Mapping[str, Any]],
    extractor: Callable[[Mapping[str, Any]], tuple[list[float], list[float]] | None],
    reducer: Callable[[tuple[list[float], list[float]]], float],
    base_excluded: int,
    *,
    eligible_divisor: int = 1,
) -> dict[str, Any]:
    predicted: list[float] = []
    actual: list[float] = []
    reasons: Counter[str] = Counter()
    eligible_games = 0
    for game in games:
        values = extractor(game)
        if values is None:
            reasons[_reason(game)] += 1
            continue
        eligible_games += 1
        predicted.extend(values[0])
        actual.extend(values[1])
    for game in games:
        if game.get("status") == "excluded":
            reasons.update(game.get("exclusion_reasons", [_reason(game)]))
    excluded_n = base_excluded + len(games) - eligible_games
    return metric_result(
        reducer((predicted, actual)) if predicted else None,
        eligible_n=(len(predicted) // eligible_divisor) if predicted else 0,
        excluded_n=excluded_n,
        reasons=reasons,
    )


def _v2_runs(game: Mapping[str, Any]) -> tuple[list[float], list[float]] | None:
    return _paired_values(game, "home_runs", "runs", model="v2")


def _baseline_runs(game: Mapping[str, Any]) -> tuple[list[float], list[float]] | None:
    actual = game.get("actual", {})
    if not isinstance(actual, Mapping) or not _number(actual.get("home_runs")) or not _number(actual.get("away_runs")):
        return None
    try:
        means = build_non_market_baseline(game)["run_means"]
    except (TypeError, ValueError, KeyError):
        return None
    return [float(means["home"]), float(means["away"])], [
        float(actual["home_runs"]), float(actual["away_runs"])
    ]


def _baseline_total(game: Mapping[str, Any]) -> tuple[list[float], list[float]] | None:
    values = _baseline_runs(game)
    if values is None:
        return None
    return [sum(values[0])], [sum(values[1])]


def _baseline_win(game: Mapping[str, Any]) -> tuple[list[float], list[int]] | None:
    actual = game.get("actual", {})
    if not isinstance(actual, Mapping) or not _number(actual.get("home_runs")) or not _number(actual.get("away_runs")):
        return None
    try:
        probabilities = build_non_market_baseline(game)["win_probabilities"]
    except (TypeError, ValueError, KeyError):
        return None
    home, away = actual["home_runs"], actual["away_runs"]
    outcomes = [1, 0, 0] if home > away else [0, 1, 0] if away > home else [0, 0, 1]
    return [probabilities["home"], probabilities["away"], probabilities["tie"]], outcomes


def _paired_values(
    game: Mapping[str, Any], prediction_key: str, actual_key: str, *, model: str = "v2"
) -> tuple[list[float], list[float]] | None:
    prediction = game.get(model, {})
    actual = game.get("actual", {})
    if not isinstance(prediction, Mapping) or not isinstance(actual, Mapping):
        return None
    prediction_names = (
        (prediction_key, prediction_key.replace("_runs", "_starter_runs"))
        if prediction_key.endswith("_runs") else (prediction_key, prediction_key)
    )
    actual_names = (
        (actual_key, actual_key.replace("_runs", "_starter_runs"))
        if actual_key.endswith("_runs") else (actual_key, actual_key)
    )
    if prediction_key == "v2_starter_ip":
        pairs = (("home_starter_ip", "home_starter_ip"), ("away_starter_ip", "away_starter_ip"))
    elif prediction_key == "v2_starter_runs":
        pairs = (("home_starter_runs", "home_starter_runs"), ("away_starter_runs", "away_starter_runs"))
    elif prediction_key == "home_runs":
        pairs = (("home_runs", "home_runs"), ("away_runs", "away_runs"))
    else:
        pairs = ((prediction_names[0], actual_names[0]),)
    if any(not _number(prediction.get(left)) or not _number(actual.get(right)) for left, right in pairs):
        return None
    return (
        [float(prediction[left]) for left, _ in pairs],
        [float(actual[right]) for _, right in pairs],
    )


def _total_values(game: Mapping[str, Any], model: str) -> tuple[list[float], list[float]] | None:
    prediction = game.get(model, {})
    actual = game.get("actual", {})
    if not isinstance(prediction, Mapping) or not isinstance(actual, Mapping):
        return None
    predicted = prediction.get("full_game_total")
    observed = actual.get("home_runs")
    away = actual.get("away_runs")
    if not _number(predicted) or not _number(observed) or not _number(away):
        return None
    return [float(predicted)], [float(observed) + float(away)]


def _win_values(game: Mapping[str, Any], model: str) -> tuple[list[float], list[float]] | None:
    prediction = game.get(model, {})
    actual = game.get("actual", {})
    if not isinstance(prediction, Mapping) or not isinstance(actual, Mapping):
        return None
    probabilities = [prediction.get("home_win_probability"), prediction.get("away_win_probability"), prediction.get("tie_probability")]
    home, away = actual.get("home_runs"), actual.get("away_runs")
    if any(not _number(value) for value in probabilities) or not _number(home) or not _number(away):
        return None
    outcomes = [1, 0, 0] if home > away else [0, 1, 0] if away > home else [0, 0, 1]
    return [float(value) for value in probabilities], outcomes


def _uo_values(game: Mapping[str, Any], model: str) -> tuple[list[float], list[float]] | None:
    prediction = game.get(model, {})
    actual = game.get("actual", {})
    market = game.get("market", {})
    market_line = market.get("total_line") if isinstance(market, Mapping) else None
    line = prediction.get("total_line", market_line)
    probability = prediction.get(
        "full_game_over_probability",
        prediction.get("over_probability"),
    )
    if model == "v1" and probability is None:
        probability = prediction.get("uo_over_probability")
    if not isinstance(actual, Mapping) or not _number(line) or not _number(probability):
        return None
    home_runs, away_runs = actual.get("home_runs"), actual.get("away_runs")
    if not _number(home_runs) or not _number(away_runs):
        return None
    total = home_runs + away_runs
    if total == line:
        return None
    return [float(probability)], [1.0 if total > line else 0.0]


def _v1_score_values(game: Mapping[str, Any]) -> tuple[list[float], list[float]] | None:
    prediction = game.get("v1", {})
    actual = game.get("actual", {})
    score = prediction.get("explicit_score") if isinstance(prediction, Mapping) else None
    if isinstance(score, Mapping):
        score = [score.get("home"), score.get("away")]
    if not isinstance(score, Sequence) or isinstance(score, (str, bytes)) or len(score) != 2:
        return None
    if any(not _number(value) for value in score):
        return None
    if not isinstance(actual, Mapping) or not _number(actual.get("home_runs")) or not _number(actual.get("away_runs")):
        return None
    return [sum(float(value) for value in score) / 2], [
        (float(actual["home_runs"]) + float(actual["away_runs"])) / 2
    ]


def _v1_win_values(game: Mapping[str, Any]) -> tuple[list[float], list[float]] | None:
    prediction = game.get("v1", {})
    actual = game.get("actual", {})
    if not isinstance(prediction, Mapping) or not isinstance(actual, Mapping):
        return None
    probability = prediction.get("home_win_probability")
    home, away = actual.get("home_runs"), actual.get("away_runs")
    if not _number(probability) or not _number(home) or not _number(away) or home == away:
        return None
    return [float(probability)], [1.0 if home > away else 0.0]


def _transfer_values(game: Mapping[str, Any]) -> tuple[list[float], list[float]] | None:
    prediction = game.get("v2", {})
    actual = game.get("actual", {})
    if not isinstance(prediction, Mapping) or not isinstance(actual, Mapping):
        return None
    values = (
        prediction.get("full_game_total"), prediction.get("first_five_total"),
        actual.get("home_runs"), actual.get("away_runs"),
        actual.get("first_five_home_runs"), actual.get("first_five_away_runs"),
    )
    if any(not _number(value) for value in values):
        return None
    predicted_transfer = float(values[0]) - float(values[1])
    actual_transfer = float(values[2]) + float(values[3]) - float(values[4]) - float(values[5])
    return [predicted_transfer], [actual_transfer]


def _correct_total_wrong_source(games: Sequence[Mapping[str, Any]], base_excluded: int) -> dict[str, Any]:
    values: list[int] = []
    reasons: Counter[str] = Counter()
    for game in games:
        prediction = game.get("v2", {})
        actual = game.get("actual", {})
        if not all(isinstance(value, Mapping) for value in (prediction, actual)):
            reasons[_reason(game)] += 1
            continue
        if not _number(prediction.get("full_game_total")) or not _number(actual.get("home_runs")) or not _number(actual.get("away_runs")):
            reasons[_reason(game)] += 1
            continue
        total_correct = round(float(prediction["full_game_total"])) == int(actual["home_runs"]) + int(actual["away_runs"])
        predicted_source = prediction.get("primary_source")
        actual_source = actual.get("primary_source")
        values.append(int(total_correct and predicted_source is not None and actual_source is not None and predicted_source != actual_source))
    return metric_result(sum(values) if values else None, eligible_n=len(values), excluded_n=base_excluded + len(games) - len(values), reasons=reasons)


def _probability_outcomes(games: Sequence[Mapping[str, Any]], model: str) -> tuple[list[float], list[int]]:
    pairs = [_win_values(game, model) for game in games]
    probabilities = [values[0][0] for values in pairs if values is not None]
    outcomes = [values[1][0] for values in pairs if values is not None]
    return probabilities, outcomes


def _uo_probability_outcomes(games: Sequence[Mapping[str, Any]], model: str) -> tuple[list[float], list[int]]:
    pairs = [_uo_values(game, model) for game in games]
    probabilities = [values[0][0] for values in pairs if values is not None]
    outcomes = [int(values[1][0]) for values in pairs if values is not None]
    return probabilities, outcomes


def _market_results(games: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    results: dict[str, dict[str, Any]] = {}
    values = []
    reasons: Counter[str] = Counter()
    for game in games:
        market = game.get("market", {})
        if not isinstance(market, Mapping) or not isinstance(market.get("total_hit"), bool):
            reasons[_reason(game)] += 1
            continue
        values.append(int(market["total_hit"]))
    results["total"] = metric_result(
        (sum(values) / len(values)) if values else None,
        eligible_n=len(values),
        excluded_n=len(games) - len(values),
        reasons=reasons,
    )
    results["total"]["hit"] = sum(values)
    return results


def _reason(game: Mapping[str, Any]) -> str:
    reasons = game.get("exclusion_reasons")
    if isinstance(reasons, Sequence) and not isinstance(reasons, (str, bytes)) and reasons:
        return str(reasons[0])
    return "missing_field"


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _pairs(predicted: Sequence[Any], actual: Sequence[Any]) -> list[tuple[float, float]]:
    if len(predicted) != len(actual):
        raise ValueError("metric sequences must have equal length")
    if any(not _number(value) for value in (*predicted, *actual)):
        raise ValueError("metric values must be numeric")
    return [(float(one), float(two)) for one, two in zip(predicted, actual)]


def _multiclass_brier(predicted: Sequence[float], actual: Sequence[int]) -> float:
    return sum((one - two) ** 2 for one, two in zip(predicted, actual))


def _multiclass_brier_mean(predicted: Sequence[float], actual: Sequence[int]) -> float:
    if len(predicted) % 3:
        raise ValueError("multiclass Brier values must contain complete outcomes")
    return _multiclass_brier(predicted, actual) / (len(predicted) / 3)


def _calibration_metric(
    games: Sequence[Mapping[str, Any]],
    extractor: Callable[[Mapping[str, Any], str], tuple[list[float], list[int]] | None],
    base_excluded: int,
) -> dict[str, Any]:
    probabilities: list[float] = []
    outcomes: list[int] = []
    excluded = base_excluded
    reasons: Counter[str] = Counter()
    for game in games:
        values = extractor(game, "v2")
        if values is None:
            reasons[_reason(game)] += 1
            excluded += 1
            continue
        if len(values[0]) == 3:
            probabilities.append(values[0][0])
            outcomes.append(values[1][0])
        else:
            probabilities.extend(values[0])
            outcomes.extend(values[1])
    return {
        "value": calibration_buckets(probabilities, outcomes) if probabilities else None,
        "eligible_n": len(probabilities),
        "excluded_n": excluded,
        "reasons": dict(sorted(reasons.items())),
    }


__all__ = [
    "CALIBRATION_EDGES",
    "brier_score",
    "brier",
    "calibration",
    "calibration_buckets",
    "evaluate_games",
    "evaluate_jsonl",
    "evaluate_predictions",
    "load_evaluation_games",
    "mean_absolute_error",
    "mae",
    "metric_result",
    "segment_transfer_error",
    "evaluate",
]


mae = mean_absolute_error
brier = brier_score
calibration = calibration_buckets
evaluate = evaluate_games
