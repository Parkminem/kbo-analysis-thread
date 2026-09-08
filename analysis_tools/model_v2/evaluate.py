"""Denominator-aware, non-market evaluation for KBO model artifacts."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
import json
from pathlib import Path
from typing import Any

from analysis_tools.model_v2.baselines import build_non_market_baseline
from analysis_tools.model_v2.first_five_monitor import first_five_total_monitor
from analysis_tools.model_v2.sources import canonical_json_hash


CALIBRATION_EDGES = tuple(index / 10 for index in range(11))
V1_FIRST_FIVE_UNDER_MINIMUM_SAMPLE_SIZE = 30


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


def v1_first_five_under_monitor(outcomes: Iterable[bool | int]) -> dict[str, Any]:
    """Summarize official V1 first-five under outcomes without recalibration."""

    values = []
    for outcome in outcomes:
        if isinstance(outcome, bool):
            values.append(int(outcome))
        elif type(outcome) is int and outcome in (0, 1):
            values.append(outcome)
        else:
            raise ValueError("V1 first-five under outcomes must be binary")
    result = metric_result(
        (sum(values) / len(values)) if values else None,
        eligible_n=len(values),
        excluded_n=0,
    )
    result.update(
        {
            "hit": sum(values),
            "minimum_sample_size": V1_FIRST_FIVE_UNDER_MINIMUM_SAMPLE_SIZE,
            "sample_status": (
                "review_ready"
                if len(values) >= V1_FIRST_FIVE_UNDER_MINIMUM_SAMPLE_SIZE
                else "monitoring"
            ),
        }
    )
    return result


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


def evaluate_games(
    games: Iterable[Mapping[str, Any]],
    *,
    first_five_monitor_rows: Sequence[Mapping[str, Any]] | Mapping[str, Any] = (),
) -> dict[str, Any]:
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
        "first_five_total_monitor": first_five_total_monitor(
            first_five_monitor_rows
        ),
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
    first_five_under = []
    first_five_reasons: Counter[str] = Counter()
    for game in games:
        v1 = game.get("v1", {})
        market = game.get("market", {})
        totals = v1.get("totals", {}) if isinstance(v1, Mapping) else {}
        direction = (
            totals.get("first_five")
            if isinstance(totals, Mapping)
            else None
        )
        outcome = (
            market.get("first_five_total_hit")
            if isinstance(market, Mapping)
            else None
        )
        if direction != "under" or not isinstance(outcome, bool):
            first_five_reasons[_reason(game)] += 1
            continue
        first_five_under.append(int(outcome))
    monitor = v1_first_five_under_monitor(first_five_under)
    monitor["excluded_n"] = len(games) - len(first_five_under)
    monitor["reasons"] = dict(sorted(first_five_reasons.items()))
    results["v1_first_five_under"] = monitor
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


@dataclass(frozen=True)
class GateResult:
    """Auditable result for one mandatory promotion condition."""

    name: str
    passed: bool
    observed: float | int | None
    required: str
    eligible_n: int
    evidence: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_PROMOTION_EPOCH_PINS = (
    "implementation_commit",
    "config_hash",
    "feature_schema_hash",
    "fitted_artifact_revision",
    "parameter_hash",
)


def build_shadow_blocks(
    enrollment_ledger: Iterable[Mapping[str, Any]],
    *,
    shadow_start: Mapping[str, Any] | None = None,
    block_size: int = 30,
) -> dict[str, Any]:
    """Validate an append-only ledger and assign verified games to blocks."""

    if block_size <= 0:
        raise ValueError("block_size must be positive")
    epoch = dict(shadow_start or {})
    rows = [dict(row) if isinstance(row, Mapping) else row for row in enrollment_ledger]
    accepted: list[Mapping[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    seen: set[str] = set()
    epoch_signature: tuple[Any, ...] | None = None
    for row in rows:
        if not isinstance(row, Mapping):
            rejected.append({"game_id": None, "reasons": ["invalid_ledger_row"]})
            continue
        game_id = row.get("game_id")
        reasons = _shadow_row_reasons(row, epoch)
        if game_id in seen:
            reasons.append("duplicate_enrollment")
        if row.get("enrolled") is False:
            reasons.append("unenrolled")
        pins = row.get("epoch_pins")
        current_signature = _epoch_signature(pins)
        if current_signature and epoch_signature and current_signature != epoch_signature:
            reasons.append("mixed_epoch")
        if current_signature and epoch_signature is None:
            epoch_signature = current_signature
        if epoch and isinstance(pins, Mapping) and any(
            pins.get(key) != epoch.get(key) for key in _PROMOTION_EPOCH_PINS
        ):
            if "mixed_epoch" not in reasons:
                reasons.append("mixed_epoch")
        if reasons:
            rejected.append({"game_id": game_id, "reasons": sorted(set(reasons))})
            continue
        seen.add(str(game_id))
        accepted.append(row)

    accepted.sort(key=lambda row: (_timestamp(row["scheduled_first_pitch"]), str(row["game_id"])))
    complete_n = len(accepted) // block_size
    blocks = []
    for index in range(complete_n):
        games = accepted[index * block_size : (index + 1) * block_size]
        blocks.append({
            "block_index": index + 1,
            "games": list(games),
            "eligible_n": len(games),
        })
    trailing = accepted[complete_n * block_size :]
    return {
        "eligible_n": len(accepted),
        "rejected_n": len(rejected),
        "rejected": rejected,
        "blocks": blocks,
        "trailing": list(trailing),
        "trailing_n": len(trailing),
        "aggregate": {
            "candidate_n": len(accepted),
            "eligible_n": len(accepted),
            "completed_block_n": len(blocks),
            "trailing_n": len(trailing),
        },
    }


def evaluate_promotion(
    enrollment_ledger: Iterable[Mapping[str, Any]],
    *,
    shadow_start: Mapping[str, Any] | None = None,
    block_size: int = 30,
    minimum_shadow_games: int = 100,
    minimum_completed_blocks: int = 3,
    aggregate_c_rate_improvement_percentage_points: float = 3.0,
    minimum_improved_first_three_blocks: int = 2,
    maximum_block_regression_percentage_points: float = 5.0,
    sensitivity_minimum_represented_games: int = 5,
    sensitivity_minimum_remaining_games: int = 60,
    sensitivity_c_rate_margin_percentage_points: float = 1.0,
    training_row_hashes: Iterable[str] = (),
    calibration_row_hashes: Iterable[str] = (),
) -> dict[str, Any]:
    """Evaluate one prospective epoch and return a deterministic gate report."""

    rows = [dict(row) if isinstance(row, Mapping) else row for row in enrollment_ledger]
    blocked_hashes = set(training_row_hashes) | set(calibration_row_hashes)
    for row in rows:
        if isinstance(row, Mapping) and (
            row.get("game_id") in blocked_hashes or row.get("row_hash") in blocked_hashes
        ):
            row["leakage"] = True
            row["leakage_reason"] = "enrolled_game_in_fit_rows"
    block_report = build_shadow_blocks(rows, shadow_start=shadow_start, block_size=block_size)
    eligible = [game for block in block_report["blocks"] for game in block["games"]]
    eligible.extend(block_report["trailing"])
    metrics = _promotion_metrics(eligible)
    gates: list[GateResult] = []
    gates.append(GateResult(
        "minimum eligible games", len(eligible) >= minimum_shadow_games,
        len(eligible), f">= {minimum_shadow_games}", len(eligible),
    ))
    gates.append(GateResult(
        "minimum completed blocks", len(block_report["blocks"]) >= minimum_completed_blocks,
        len(block_report["blocks"]), f">= {minimum_completed_blocks}", len(eligible),
    ))
    aggregate_improvement = (metrics["v1_c_rate"] - metrics["v2_c_rate"]) * 100
    gates.append(GateResult(
        "aggregate C-rate improvement", aggregate_improvement >= aggregate_c_rate_improvement_percentage_points,
        round(aggregate_improvement, 6), f">= {aggregate_c_rate_improvement_percentage_points} percentage points",
        metrics["script_eligible_n"],
    ))

    block_results = [_block_result(block["games"], block["block_index"]) for block in block_report["blocks"]]
    first_three = block_results[:3]
    improved_n = sum(result["improvement_percentage_points"] > 0 for result in first_three)
    worst_regression = max(
        ((result["v2_c_rate"] - result["v1_c_rate"]) * 100 for result in block_results),
        default=0.0,
    )
    gates.append(GateResult(
        "first three block stability", improved_n >= minimum_improved_first_three_blocks,
        improved_n, f">= {minimum_improved_first_three_blocks} improved blocks",
        sum(result["eligible_n"] for result in first_three),
        tuple(f"block {result['block_index']}: {result['improvement_percentage_points']:.3f}pp" for result in first_three),
    ))
    gates.append(GateResult(
        "maximum block regression", worst_regression <= maximum_block_regression_percentage_points,
        round(worst_regression, 6), f"<= {maximum_block_regression_percentage_points} percentage points",
        sum(result["eligible_n"] for result in block_results),
        tuple(f"block {result['block_index']}: {result['v2_c_rate'] - result['v1_c_rate']:.3f}pp" for result in block_results),
    ))
    gates.extend(_metric_gates(metrics))
    evidence_failures = _evidence_failure_names(block_report["rejected"])
    gates.append(GateResult(
        "odds isolation", "odds_isolation_failure" not in evidence_failures,
        None if "odds_isolation_failure" not in evidence_failures else 1,
        "no odds in model features", len(eligible), tuple(sorted(evidence_failures)),
    ))
    gates.append(GateResult(
        "shadow evidence integrity", not evidence_failures,
        0 if not evidence_failures else len(evidence_failures),
        "no leakage/identity/snapshot failure", len(eligible), tuple(sorted(evidence_failures)),
    ))
    sensitivity = _leave_one_group_out(
        eligible,
        minimum_represented_games=sensitivity_minimum_represented_games,
        minimum_remaining_games=sensitivity_minimum_remaining_games,
        c_rate_margin_percentage_points=sensitivity_c_rate_margin_percentage_points,
    )
    gates.append(GateResult(
        "leave-one-group-out sensitivity", sensitivity["passed"],
        sensitivity["checked_n"],
        f"all groups pass; represented >= {sensitivity_minimum_represented_games}, remaining >= {sensitivity_minimum_remaining_games}",
        len(eligible), tuple(sensitivity["failures"]),
    ))

    sample_gate_names = {"minimum eligible games", "minimum completed blocks"}
    sample_ok = all(gate.passed for gate in gates if gate.name in sample_gate_names)
    sensitivity_size_deferred = sensitivity["size_deferred"]
    decision = "PROMOTE" if all(gate.passed for gate in gates) else (
        "DEFER" if not sample_ok or sensitivity_size_deferred else "REJECT"
    )
    return {
        "decision": decision,
        "gates": gates,
        "gates_by_name": {gate.name: gate for gate in gates},
        "metrics": metrics,
        "comparators": {
            "script_grade": "simultaneously_frozen_v1",
            "starter_ip": "training_only_role_specific_baseline",
            "starter_runs": "training_only_role_specific_baseline",
            "team_runs": "predeclared_non_market_baseline",
            "win_probability": "predeclared_non_market_baseline",
            "explicit_score": "simultaneously_frozen_v1_shared_numeric_subset",
        },
        "blocks": block_results,
        "trailing": block_report["trailing"],
        "trailing_n": block_report["trailing_n"],
        "rejected": block_report["rejected"],
        "sensitivity": sensitivity,
    }


def write_promotion_reports(report: Mapping[str, Any], output_dir: str | Path) -> dict[str, Path]:
    """Write machine-readable JSON and a compact Markdown promotion report."""

    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    machine = output / "promotion.json"
    markdown = output / "promotion.md"
    machine.write_text(json.dumps(_promotion_json(report), sort_keys=True, indent=2) + "\n", encoding="utf-8")
    lines = [
        "# KBO V2 Promotion",
        "",
        f"decision: {report['decision']}",
        f"eligible_n: {report['metrics']['eligible_n']}",
        f"trailing aggregate games: {report['trailing_n']}",
        f"aggregate C-rate: V1 {report['metrics']['v1_c_rate']:.3f}, V2 {report['metrics']['v2_c_rate']:.3f}",
        "",
        "## Gates",
        "",
        "| gate | passed | observed | required | eligible_n |",
        "| --- | --- | ---: | --- | ---: |",
    ]
    for gate in report["gates"]:
        lines.append(f"| {gate.name} | {gate.passed} | {gate.observed} | {gate.required} | {gate.eligible_n} |")
    lines.extend(("", "## Comparators", ""))
    for metric, comparator in report.get("comparators", {}).items():
        lines.append(f"- {metric}: {comparator}")
    lines.extend(("", "## Leave-One-Group-Out", "", "| group | represented_n | remaining_n | passed |", "| --- | ---: | ---: | --- |"))
    for result in report["sensitivity"]["results"]:
        lines.append(f"| {result['group']} | {result['represented_n']} | {result['remaining_n']} | {result['passed']} |")
    markdown.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"json": machine, "markdown": markdown}


def _shadow_row_reasons(row: Mapping[str, Any], epoch: Mapping[str, Any]) -> list[str]:
    reasons: list[str] = []
    if row.get("schema_version") != "shadow-enrollment.v1":
        reasons.append("not_enrollment_ledger")
    if not row.get("game_id"):
        reasons.append("missing_game_id")
    postgame = row.get("postgame") if isinstance(row.get("postgame"), Mapping) else {}
    official_status = row.get("official_status", postgame.get("official_status"))
    official_revision = row.get("official_postgame_revision", postgame.get("revision"))
    first_pitch = _timestamp(row.get("scheduled_first_pitch"))
    if first_pitch is None:
        reasons.append("invalid_first_pitch")
    elif epoch:
        shadow_start = _timestamp(epoch.get("shadow_start"))
        if shadow_start is None:
            reasons.append("invalid_shadow_start")
        elif first_pitch < shadow_start:
            reasons.append("pre_shadow")
    exclusion_reasons = row.get("exclusion_reasons", ())
    if isinstance(exclusion_reasons, (str, bytes)) or not isinstance(exclusion_reasons, Sequence):
        exclusion_reasons = ()
    if row.get("diagnostic") or "diagnostic" in exclusion_reasons:
        reasons.append("diagnostic_set")
    if row.get("retrospective") or "retrospective" in exclusion_reasons:
        reasons.append("retrospective_prediction")
    v2_artifact = row.get("v2_artifact") if isinstance(row.get("v2_artifact"), Mapping) else {}
    v2_output = row.get("v2") if isinstance(row.get("v2"), Mapping) else {}
    if row.get("prelineup") or row.get("final_lineup") is False or v2_output.get("final_lineup") is False:
        reasons.append("prelineup")
    if row.get("identity_conflict") or row.get("identity_ok") is False or any(
        token in str(reason).casefold() for reason in exclusion_reasons for token in ("identity", "same_name")
    ):
        reasons.append("identity_conflict")
    if row.get("leakage") or row.get("leakage_reasons"):
        reasons.append(row.get("leakage_reason", "leakage"))
    if row.get("snapshot_failure") or row.get("immutable_snapshot_failure") or row.get("snapshot_valid") is False or row.get("snapshot_ok") is False:
        reasons.append("snapshot_failure")
    if row.get("canceled") or official_status in {"CANCELED", "CANCELLED", "canceled", "cancelled"}:
        reasons.append("canceled")
    if row.get("status") in {"excluded", "EXCLUDED"} or official_status not in {"FINAL", "final"}:
        reasons.append("non_final_postgame")
    postgame_revision = row.get("postgame_revision", postgame.get("revision"))
    if not official_revision:
        reasons.append("missing_official_postgame")
    elif postgame_revision != official_revision:
        reasons.append("official_postgame_mismatch")
    if epoch:
        if any(key not in epoch for key in (*_PROMOTION_EPOCH_PINS, "shadow_start", "threshold_snapshot_hash")):
            reasons.append("invalid_shadow_start")
        if row.get("shadow_start") != epoch.get("shadow_start"):
            reasons.append("epoch_start_mismatch")
        pins = row.get("epoch_pins")
        if not isinstance(pins, Mapping) or any(pins.get(key) != epoch.get(key) for key in _PROMOTION_EPOCH_PINS):
            reasons.append("mixed_epoch")
        if row.get("threshold_snapshot_hash") != epoch.get("threshold_snapshot_hash"):
            reasons.append("threshold_snapshot_mismatch")
        for key in ("v1_threshold_snapshot_hash", "v2_threshold_snapshot_hash"):
            if key in row and row.get(key) != epoch.get("threshold_snapshot_hash"):
                reasons.append("threshold_snapshot_mismatch")
        for key in ("v1_store_revision", "v2_store_revision"):
            if key in row and row.get(key) != epoch.get("artifact_store_revision"):
                reasons.append("artifact_store_revision_mismatch")
    for key in ("v1_stored_at", "v2_stored_at", "stored_at"):
        stored = _timestamp(row.get(key))
        if row.get(key) is not None and stored is None:
            reasons.append("invalid_store_timestamp")
        if first_pitch and stored and stored >= first_pitch:
            reasons.append("post_first_pitch")
        if epoch and stored and _timestamp(epoch.get("shadow_start")) and stored < _timestamp(epoch.get("shadow_start")):
            reasons.append("retrospective_prediction")
    for label in ("v1_artifact", "v2_artifact"):
        artifact = row.get(label)
        if not isinstance(artifact, Mapping):
            continue
        artifact_hash = artifact.get("artifact_hash")
        if artifact_hash is not None and not _is_sha256(artifact_hash):
            reasons.append("invalid_artifact_hash")
        if artifact_hash and canonical_json_hash({key: value for key, value in artifact.items() if key != "artifact_hash"}) != artifact_hash:
            reasons.append("artifact_hash_mismatch")
        expected_hash = row.get(f"{label}_hash")
        if expected_hash is not None and not _is_sha256(expected_hash):
            reasons.append("invalid_artifact_hash")
        if expected_hash and expected_hash != artifact_hash:
            reasons.append("artifact_hash_mismatch")
        store = artifact.get("artifact_store") if isinstance(artifact.get("artifact_store"), Mapping) else artifact
        if epoch and isinstance(store, Mapping) and store.get("revision") is not None and store.get("revision") != epoch.get("artifact_store_revision"):
            reasons.append("artifact_store_revision_mismatch")
        generated = _timestamp(artifact.get("generated_at"))
        stored = _timestamp(store.get("stored_at"))
        if first_pitch and ((generated and generated >= first_pitch) or (stored and stored >= first_pitch)):
            reasons.append("post_first_pitch")
        artifact_first_pitch = _timestamp(artifact.get("scheduled_first_pitch"))
        if first_pitch and artifact_first_pitch and artifact_first_pitch != first_pitch:
            reasons.append("first_pitch_mismatch")
        if generated and stored and generated > stored:
            reasons.append("artifact_time_order")
        if epoch and generated and _timestamp(epoch.get("shadow_start")) and generated < _timestamp(epoch.get("shadow_start")):
            reasons.append("retrospective_prediction")
        if epoch and stored and _timestamp(epoch.get("shadow_start")) and stored < _timestamp(epoch.get("shadow_start")):
            reasons.append("retrospective_prediction")
        if label == "v2_artifact" and ("status" in artifact or "final_lineup" in artifact):
            if artifact.get("status") not in {"final", "final-lineup"} or artifact.get("final_lineup") is not True:
                reasons.append("prelineup")
        if epoch and label == "v2_artifact":
            for key in _PROMOTION_EPOCH_PINS:
                if key in artifact and artifact.get(key) != epoch.get(key):
                    reasons.append("mixed_epoch")
            if "threshold_snapshot_hash" in artifact and artifact.get("threshold_snapshot_hash") != epoch.get("threshold_snapshot_hash"):
                reasons.append("threshold_snapshot_mismatch")
    for key in ("v1_artifact_hash", "v2_artifact_hash"):
        if key in row and not _is_sha256(row.get(key)):
            reasons.append("invalid_artifact_hash")
    features = row.get("v2", {}).get("features", {}) if isinstance(row.get("v2"), Mapping) else {}
    if not row.get("odds_isolated", True) or _contains_odds(features):
        reasons.append("odds_isolation_failure")
    return reasons


def _promotion_metrics(games: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    script_games = [game for game in games if _script_values(game) is not None]
    v1_c = sum(_script_values(game)[0] for game in script_games)
    v2_c = sum(_script_values(game)[1] for game in script_games)
    metrics: dict[str, Any] = {
        "eligible_n": len(games),
        "script_eligible_n": len(script_games),
        "v1_c_rate": v1_c / len(script_games) if script_games else 1.0,
        "v2_c_rate": v2_c / len(script_games) if script_games else 1.0,
    }
    metrics["aggregate_c_rate"] = {
        "v1": metrics["v1_c_rate"],
        "v2": metrics["v2_c_rate"],
        "improvement_percentage_points": (metrics["v1_c_rate"] - metrics["v2_c_rate"]) * 100,
        "eligible_n": len(script_games),
    }
    for name, extractor in (
        ("starter_ip", _starter_ip_values),
        ("starter_runs", _starter_runs_values),
        ("team_runs", _team_runs_values),
        ("win_probability", _win_probability_values),
    ):
        values = [extractor(game) for game in games]
        pairs = [value for value in values if value is not None]
        if name == "win_probability":
            v2_value = _brier([value[0] for value in pairs], [value[1] for value in pairs])
            baseline_value = _brier([value[2] for value in pairs], [value[1] for value in pairs])
        else:
            v2_values = [item for value in pairs for item in value[0]]
            actual_values = [item for value in pairs for item in value[1]]
            baseline_values = [item for value in pairs for item in value[2]]
            v2_value = mean_absolute_error(v2_values, actual_values) if v2_values else None
            baseline_value = mean_absolute_error(baseline_values, actual_values) if baseline_values else None
        metrics[f"v2_{name}"] = v2_value
        metrics[f"baseline_{name}"] = baseline_value
        metrics[f"{name}_eligible_n"] = len(pairs)
    score_pairs = [
        (_score_values(game, "v1"), _score_values(game, "v2"))
        for game in games
    ]
    score_pairs = [pair for pair in score_pairs if pair[0] is not None and pair[1] is not None]
    metrics["v1_score_mae"] = mean_absolute_error(
        [value for pair in score_pairs for value in pair[0][0]],
        [value for pair in score_pairs for value in pair[0][1]],
    ) if score_pairs else None
    metrics["v2_score_mae"] = mean_absolute_error(
        [value for pair in score_pairs for value in pair[1][0]],
        [value for pair in score_pairs for value in pair[1][1]],
    ) if score_pairs else None
    metrics["v1_score_eligible_n"] = len(score_pairs)
    return metrics


def _metric_gates(metrics: Mapping[str, Any]) -> list[GateResult]:
    gates = []
    for name, label in (("starter_ip", "starter IP baseline"), ("starter_runs", "starter runs baseline"), ("team_runs", "team-runs baseline"), ("win_probability", "win-probability Brier baseline")):
        v2_value = metrics[f"v2_{name}"]
        baseline = metrics[f"baseline_{name}"]
        passed = v2_value is not None and baseline is not None and v2_value < baseline
        gates.append(GateResult(label, passed, None if v2_value is None or baseline is None else round(baseline - v2_value, 6), "V2 must be strictly better", metrics[f"{name}_eligible_n"]))
    v1_score = metrics["v1_score_mae"]
    v2_score = metrics["v2_score_mae"]
    gates.append(GateResult("V1 explicit score MAE", v2_score is not None and v1_score is not None and v2_score <= v1_score, None if v1_score is None or v2_score is None else round(v1_score - v2_score, 6), "V2 <= V1 on shared eligible subset", metrics["v1_score_eligible_n"]))
    return gates


def _block_result(games: Sequence[Mapping[str, Any]], index: int) -> dict[str, Any]:
    metrics = _promotion_metrics(games)
    return {
        "block_index": index,
        "eligible_n": len(games),
        "v1_c_rate": metrics["v1_c_rate"],
        "v2_c_rate": metrics["v2_c_rate"],
        "improvement_percentage_points": (metrics["v1_c_rate"] - metrics["v2_c_rate"]) * 100,
        "game_ids": [game.get("game_id") for game in games],
        "metrics": metrics,
    }


def _leave_one_group_out(games: Sequence[Mapping[str, Any]], *, minimum_represented_games: int, minimum_remaining_games: int, c_rate_margin_percentage_points: float) -> dict[str, Any]:
    groups: list[tuple[str, set[int]]] = []
    team_values = sorted({str(game.get(field)) for game in games for field in ("home_team", "away_team") if game.get(field) is not None})
    for value in team_values:
        indexes = {
            index for index, game in enumerate(games)
            if value in {str(game.get("home_team")), str(game.get("away_team"))}
        }
        groups.append((f"team:{value}", indexes))
    for field, prefix in (("park", "park"), ("iso_week", "week")):
        values = sorted({str(game.get(field)) for game in games}) if field == "park" else sorted({_week_key(game) for game in games})
        for value in values:
            indexes = {
                index for index, game in enumerate(games)
                if (str(game.get(field)) if field == "park" else _week_key(game)) == value
            }
            groups.append((f"{prefix}:{value}", indexes))
    results = []
    failures = []
    size_deferred = False
    for name, indexes in groups:
        represented = len(indexes)
        remaining = len(games) - represented
        if represented < minimum_represented_games:
            continue
        if remaining < minimum_remaining_games:
            size_deferred = True
            failures.append(f"{name}: remaining_n={remaining} < {minimum_remaining_games}")
            results.append({"group": name, "represented_n": represented, "remaining_n": remaining, "passed": False, "reason": "insufficient_remaining"})
            continue
        subset = [game for index, game in enumerate(games) if index not in indexes]
        metrics = _promotion_metrics(subset)
        c_ok = (metrics["v1_c_rate"] - metrics["v2_c_rate"]) * 100 >= c_rate_margin_percentage_points
        metric_ok = all(
            metrics[f"v2_{name}"] is not None and metrics[f"baseline_{name}"] is not None and metrics[f"v2_{name}"] - metrics[f"baseline_{name}"] <= 0
            for name in ("starter_ip", "starter_runs", "team_runs", "win_probability")
        )
        passed = c_ok and metric_ok
        if not passed:
            failures.append(name)
        results.append({"group": name, "represented_n": represented, "remaining_n": remaining, "passed": passed, "c_rate_improvement_percentage_points": round((metrics["v1_c_rate"] - metrics["v2_c_rate"]) * 100, 6), "metric_deltas": {name: round(metrics[f"v2_{name}"] - metrics[f"baseline_{name}"], 6) for name in ("starter_ip", "starter_runs", "team_runs", "win_probability")}})
    return {"passed": bool(results) and not failures, "checked_n": len(results), "size_deferred": size_deferred, "failures": failures, "results": results}


def _script_values(game: Mapping[str, Any]) -> tuple[int, int] | None:
    v1 = game.get("v1", {})
    v2 = game.get("v2", {})
    if not isinstance(v1, Mapping) or not isinstance(v2, Mapping):
        return None
    if v1.get("script_grade") not in {"A", "B", "C"} or v2.get("script_grade") not in {"A", "B", "C"}:
        return None
    return int(v1["script_grade"] == "C"), int(v2["script_grade"] == "C")


def _starter_ip_values(game: Mapping[str, Any]):
    return _paired_metric(game, "starter_ip", ("home_starter_ip", "away_starter_ip"))


def _starter_runs_values(game: Mapping[str, Any]):
    return _paired_metric(game, "starter_runs", ("home_starter_runs", "away_starter_runs"))


def _team_runs_values(game: Mapping[str, Any]):
    v2 = game.get("v2", {})
    baseline = game.get("baseline", {})
    actual = game.get("actual", {})
    v2_values = _pair(v2.get("team_runs") if isinstance(v2, Mapping) else None, v2, "home_runs", "away_runs")
    baseline_values = _pair(baseline.get("team_runs") if isinstance(baseline, Mapping) else None, baseline, "home_runs", "away_runs")
    actual_values = _pair(actual.get("team_runs") if isinstance(actual, Mapping) else None, actual, "home_runs", "away_runs")
    if not v2_values or not baseline_values or not actual_values:
        return None
    return v2_values, actual_values, baseline_values


def _paired_metric(game: Mapping[str, Any], key: str, actual_keys: tuple[str, str]):
    v2 = game.get("v2", {})
    baseline = game.get("baseline", {})
    actual = game.get("actual", {})
    if not all(isinstance(value, Mapping) for value in (v2, baseline, actual)):
        return None
    v2_values = _pair(v2.get(key), v2, *actual_keys)
    baseline_values = _pair(baseline.get(key), baseline, *actual_keys)
    actual_values = [actual.get(name) for name in actual_keys]
    if not v2_values or not baseline_values or any(not _number(value) for value in actual_values):
        return None
    return v2_values, [float(value) for value in actual_values], baseline_values


def _pair(value: Any, fallback: Mapping[str, Any], first: str, second: str) -> list[float] | None:
    if isinstance(value, Mapping):
        values = [value.get("home", value.get(first)), value.get("away", value.get(second))]
    else:
        values = [fallback.get(first), fallback.get(second)]
    return [float(item) for item in values] if all(_number(item) for item in values) else None


def _win_probability_values(game: Mapping[str, Any]):
    v2 = game.get("v2", {})
    baseline = game.get("baseline", {})
    actual = game.get("actual", {})
    if not all(isinstance(value, Mapping) for value in (v2, baseline, actual)) or actual.get("winner") not in {"home", "away"}:
        return None
    v2_probability = v2.get("home_win_probability")
    baseline_probability = baseline.get("home_win_probability")
    if not _number(v2_probability) or not _number(baseline_probability):
        return None
    return float(v2_probability), float(actual["winner"] == "home"), float(baseline_probability)


def _score_values(game: Mapping[str, Any], model: str):
    prediction = game.get(model, {})
    actual = game.get("actual", {})
    if not isinstance(prediction, Mapping) or not isinstance(actual, Mapping):
        return None
    score = prediction.get("explicit_score")
    if isinstance(score, Mapping):
        values = [score.get("home"), score.get("away")]
    elif isinstance(score, Sequence) and not isinstance(score, (str, bytes)):
        values = list(score)
    else:
        return None
    actual_values = [actual.get("home_runs"), actual.get("away_runs")]
    if len(values) != 2 or any(not _number(value) for value in (*values, *actual_values)):
        return None
    return [float(value) for value in values], [float(value) for value in actual_values]


def _brier(predicted: Sequence[float], actual: Sequence[float]) -> float | None:
    return brier_score(predicted, actual) if predicted else None


def _evidence_failure_names(rejected: Sequence[Mapping[str, Any]]) -> set[str]:
    names = set()
    for row in rejected:
        for reason in row.get("reasons", ()):
            names.add(reason)
    return names


def _epoch_signature(pins: Any) -> tuple[Any, ...] | None:
    if not isinstance(pins, Mapping) or any(key not in pins for key in _PROMOTION_EPOCH_PINS):
        return None
    return tuple(pins[key] for key in _PROMOTION_EPOCH_PINS)


def _timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(hours=9):
        return None
    return parsed


def _is_sha256(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) == len("sha256:") + 64
        and value.startswith("sha256:")
        and all(character in "0123456789abcdef" for character in value[7:])
    )


def _week_key(game: Mapping[str, Any]) -> str:
    timestamp = _timestamp(game.get("scheduled_first_pitch"))
    if timestamp is None:
        return "invalid"
    monday = timestamp.date() - timedelta(days=timestamp.weekday())
    return monday.isoformat()


def _contains_odds(value: Any) -> bool:
    if isinstance(value, Mapping):
        return any(_is_forbidden_odds_key(key) or _contains_odds(item) for key, item in value.items())
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        return any(_contains_odds(item) for item in value)
    return False


def _is_forbidden_odds_key(key: Any) -> bool:
    compact = "".join(character for character in str(key).casefold() if character.isalnum())
    return "odds" in compact and not compact.endswith(("oddsratio", "oddsratios", "logodds"))


def _promotion_json(value: Any) -> Any:
    if isinstance(value, GateResult):
        return value.to_dict()
    if isinstance(value, Mapping):
        return {str(key): _promotion_json(item) for key, item in value.items() if key != "gates_by_name"}
    if isinstance(value, (list, tuple)):
        return [_promotion_json(item) for item in value]
    return value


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
    "v1_first_five_under_monitor",
    "segment_transfer_error",
    "GateResult",
    "build_shadow_blocks",
    "evaluate_promotion",
    "write_promotion_reports",
    "evaluate",
]


mae = mean_absolute_error
brier = brier_score
calibration = calibration_buckets
evaluate = evaluate_games
