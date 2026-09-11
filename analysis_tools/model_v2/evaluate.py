"""Denominator-aware, non-market evaluation for KBO model artifacts."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import random
import re
import secrets
import subprocess
import tempfile
from typing import Any

from analysis_tools.model_v2.baselines import build_non_market_baseline
from analysis_tools.model_v2.calibration_acceptance import (
    ACCEPTANCE_SCHEMA,
    COMPONENTS,
    EVALUATOR_SCHEMA,
    build_paired_cohort,
    canonical_json_bytes,
    chronological_blocks,
    compile_repeated_error_replay,
    paired_bootstrap_interval,
    replay_variant_components,
    validate_pregame_feature_lineage,
    _entry_metadata,
    _load_authoritative_frozen_snapshots,
    _open_output_parent,
    _read_regular_entry,
    _validate_replay_publication_bytes,
    _verify_pinned_directory_path,
    _write_fsynced_entry,
)
from analysis_tools.model_v2.first_five_calibration import (
    calibration_builder_revision as first_five_calibration_builder_revision,
)
from analysis_tools.model_v2.first_five_monitor import first_five_total_monitor
from analysis_tools.model_v2.handoff_residual import (
    calibration_builder_revision as handoff_calibration_builder_revision,
)
from analysis_tools.model_v2.run_conversion_support import (
    calibration_builder_revision as run_conversion_calibration_builder_revision,
)
from analysis_tools.model_v2.secure_read import (
    PinnedTreeSnapshot,
    SecureReadBudget,
    SecureReadError,
    TreeReadLimits,
    read_optional_pinned_regular_file_at,
    read_pinned_regular_file as _secure_read_pinned_regular_file,
    read_pinned_tree,
    read_pinned_tree_descriptor,
)
from analysis_tools.model_v2.training_store import (
    TrainingStoreError,
    open_root_handle,
)
from analysis_tools.model_v2.sources import canonical_json_hash


CALIBRATION_EDGES = tuple(index / 10 for index in range(11))
V1_FIRST_FIVE_UNDER_MINIMUM_SAMPLE_SIZE = 30
_GIT_COMMIT = re.compile(r"^[0-9a-f]{40}$")
_MAX_EVALUATOR_INPUT_BYTES = 32 * 1024 * 1024
_MAX_REPLAY_PUBLICATION_FILE_BYTES = 128 * 1024 * 1024
_MAX_REPLAY_PUBLICATION_TOTAL_BYTES = 256 * 1024 * 1024
_MAX_REPLAY_PUBLICATION_MEMBERS = 8
_MAX_REPLAY_PUBLICATION_DEPTH = 2
_MAX_FROZEN_INPUT_FILE_BYTES = 32 * 1024 * 1024
_MAX_FROZEN_INPUT_TOTAL_BYTES = 256 * 1024 * 1024
_MAX_FROZEN_INPUT_MEMBERS = 16_384
_MAX_FROZEN_INPUT_DEPTH = 8
_MAX_EVALUATOR_CAPTURE_TOTAL_BYTES = 512 * 1024 * 1024
_MAX_EVALUATOR_CAPTURE_MEMBERS = 32_768
_MAX_OFFICIAL_PUBLICATION_FILE_BYTES = 32 * 1024 * 1024
_MAX_OFFICIAL_PUBLICATION_TOTAL_BYTES = 128 * 1024 * 1024
_MAX_OFFICIAL_PUBLICATION_MEMBERS = 4096
_MAX_OFFICIAL_PUBLICATION_DEPTH = 16


@dataclass(frozen=True)
class _CapturedFrozenInputs:
    snapshot: PinnedTreeSnapshot
    source_files: Mapping[str, bytes]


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


_INITIAL_VALIDATION_START = date(2026, 3, 1)
_INITIAL_VALIDATION_END = date(2026, 6, 18)
_FROZEN_REPLAY_START = date(2026, 6, 19)
_FROZEN_REPLAY_END = date(2026, 9, 8)
_REPEATED_ERROR_DIAGNOSTIC_DATES = frozenset({
    "2026-09-01", "2026-09-02", "2026-09-03", "2026-09-08",
})
_REPLAY_VARIANT_BY_COMPONENT = {
    "first_five": "first-five",
    "handoff": "handoff",
    "run_conversion": "run-conversion",
}
_OFFICIAL_SUMMARY_FIELDS = frozenset({
    "aggregate", "audit_population", "audit_record_status", "calibrated_replay",
    "displayed_integrated_priority_results", "frozen_pipeline_priority_results",
    "frozen_priority_results", "game_date", "games", "grading_rubric",
    "guardrail_observations", "limitations", "model_changes_applied",
    "model_updated", "monitoring_candidates", "official_schedule",
    "official_schedule_source", "pregame_frozen_at", "pregame_frozen_input_hash",
    "pregame_publication_build_key", "pregame_publication_metadata_limitations",
    "pregame_published_at", "pregame_snapshot_id", "priority_results",
    "repeated_error_candidates", "repeated_improvement_candidates", "reviewed_at",
    "schema_version", "source_finalization", "v1_generated_at", "v1_only",
    "v1_priority_results", "v1_summary", "v2_diagnostic",
    "v2_postgame_backfill_forbidden", "v2_priority_results",
    "v2_prospective_summary", "variance_observations",
})
_OFFICIAL_GAME_FIELDS = frozenset({
    "audit_candidate", "away", "away_team", "bridge_outcomes",
    "exclusion_reasons", "final_score", "first_five_score", "game_id",
    "handoff", "home", "home_team", "inning_runs", "official_status",
    "predicted_score", "predicted_score_v1", "predicted_score_v2",
    "primary_cause", "product_results", "record_completion_status",
    "record_source", "relay_source", "repeated_error_tags", "script_grade",
    "secondary_tags", "starter_lines", "team_lines", "v1_grade",
    "v1_product_count", "v1_product_hits", "v1_product_results",
    "v2_diagnostic_grade", "v2_directional_grade", "v2_predicted_score",
    "v2_product_count", "v2_product_hits", "v2_product_results",
})


def evaluate_repeated_error_replay_roots(
    *,
    config: Path,
    fitted: Path,
    baseline_root: Path,
    candidate_roots: Mapping[str, Path | None],
    active_artifacts: Mapping[str, Path | None],
    frozen_pregame_root: Path,
    official_postgame_root: Path,
    implementation_revision: str,
    bootstrap_seed: int,
    bootstrap_resamples: int,
    output: Path,
) -> dict[str, Any]:
    """Evaluate checksum-bound replay roots and publish one decision report."""

    _require_bootstrap_contract(bootstrap_seed, bootstrap_resamples)
    authoritative_revision = _evaluator_revision()
    if implementation_revision != authoritative_revision:
        raise ValueError(
            "implementation revision does not match authoritative evaluator revision"
        )
    implementation_revision = authoritative_revision
    expected_root_names = {*COMPONENTS, "combined"}
    if not isinstance(candidate_roots, Mapping) or set(candidate_roots) != expected_root_names:
        raise ValueError("candidate roots must name every independent and combined variant")
    capture_budget = SecureReadBudget(
        max_total_bytes=_MAX_EVALUATOR_CAPTURE_TOTAL_BYTES,
        max_members=_MAX_EVALUATOR_CAPTURE_MEMBERS,
    )
    frozen_inputs = _capture_frozen_inputs(
        Path(frozen_pregame_root), budget=capture_budget
    )
    baseline, loaded_roots, pinned_input_hashes = (
        _independently_recompile_replay_roots(
            config=Path(config),
            fitted=Path(fitted),
            baseline_root=Path(baseline_root),
            candidate_roots=candidate_roots,
            active_artifacts=active_artifacts,
            frozen_inputs=frozen_inputs,
            capture_budget=capture_budget,
            seed=bootstrap_seed,
        )
    )
    config_sha256 = pinned_input_hashes["config_sha256"]
    baseline_manifest = baseline["manifest"]
    if baseline_manifest["variant"] != "baseline":
        raise ValueError("baseline replay root must use the baseline variant")
    if baseline_manifest["config_sha256"] != config_sha256:
        raise ValueError("baseline replay config does not match evaluator config")

    official_rows, official_lineage = _load_official_postgame_rows(
        Path(official_postgame_root), budget=capture_budget
    )
    metrics: dict[str, Any] = {}
    cohorts: dict[str, Any] = {}
    decisions: dict[str, Any] = {}
    for component in COMPONENTS:
        replay = loaded_roots[component]
        if replay is None:
            component_result = _deferred_component_result(
                component, "candidate_root_not_supplied"
            )
            component_cohorts: dict[str, Any] = {}
            artifact_sha256 = None
        else:
            component_result, component_cohorts = _evaluate_component_root(
                component=component,
                baseline_rows=baseline["rows"],
                candidate_rows=replay["rows"],
                official_rows=official_rows,
                seed=bootstrap_seed,
                resamples=bootstrap_resamples,
            )
            artifact_sha256 = replay["manifest"]["artifact_lineage"][component][
                "sha256"
            ]
        metrics[component] = component_result
        cohorts[component] = component_cohorts
        decisions[component] = _acceptance_decision(
            component_result, artifact_sha256
        )

    combined = loaded_roots["combined"]
    if combined is None:
        combined_result = _deferred_component_result(
            "combined", "candidate_root_not_supplied"
        )
        combined_cohorts: dict[str, Any] = {}
        combined_artifact_sha256 = None
    else:
        combined_components = {}
        combined_cohorts = {}
        for component in COMPONENTS:
            result, paired = _evaluate_component_root(
                component=component,
                baseline_rows=baseline["rows"],
                candidate_rows=combined["rows"],
                official_rows=official_rows,
                seed=bootstrap_seed,
                resamples=bootstrap_resamples,
            )
            combined_components[component] = result
            combined_cohorts[component] = paired
        statuses = [value["status"] for value in combined_components.values()]
        independent_statuses = [metrics[name]["status"] for name in COMPONENTS]
        combined_status = (
            "failed"
            if "failed" in (*statuses, *independent_statuses)
            else "deferred"
            if "deferred" in (*statuses, *independent_statuses)
            else "passed"
        )
        combined_result = {
            "component": "combined",
            "status": combined_status,
            "independent_component_statuses": dict(zip(COMPONENTS, independent_statuses)),
            "component_metrics": combined_components,
        }
        combined_artifact_sha256 = combined["manifest"]["sha256"]
    metrics["combined"] = combined_result
    cohorts["combined"] = combined_cohorts
    decisions["combined"] = _acceptance_decision(
        combined_result, combined_artifact_sha256
    )

    lifecycle = {
        component: (
            "replay_accepted"
            if decisions[component]["status"] == "passed"
            else "legacy_uncalibrated"
        )
        for component in COMPONENTS
    }
    evaluation = {
        "implementation_revision": implementation_revision,
        "bootstrap": {
            "seed": bootstrap_seed,
            "resamples": bootstrap_resamples,
            "confidence_level": 0.95,
            "interval": "two_sided_percentile",
            "resampling_unit": "game",
        },
        "date_windows": {
            "initial_validation": {
                "start": _INITIAL_VALIDATION_START.isoformat(),
                "end": _INITIAL_VALIDATION_END.isoformat(),
            },
            "frozen_replay": {
                "start": _FROZEN_REPLAY_START.isoformat(),
                "end": _FROZEN_REPLAY_END.isoformat(),
            },
        },
        "official_result_lineage": official_lineage,
        "replay_roots": {
            "baseline": _replay_root_lineage(baseline_manifest),
            **{
                name: (
                    None
                    if loaded_roots[name] is None
                    else _replay_root_lineage(loaded_roots[name]["manifest"])
                )
                for name in (*COMPONENTS, "combined")
            },
        },
        "cohorts": cohorts,
        "metrics": metrics,
        "lifecycle": lifecycle,
        "combined_replay_decision": decisions["combined"]["status"],
    }
    report = {
        "schema_version": ACCEPTANCE_SCHEMA,
        "created_at": baseline_manifest["created_at"],
        "official_result_sha256": official_lineage["publication_sha256"],
        "config_sha256": config_sha256,
        "baseline_sha256": baseline_manifest["sha256"],
        "cohort_sha256": canonical_json_hash(cohorts),
        "compiler_commit": baseline_manifest["compiler_commit"],
        "simulator_commit": baseline_manifest["simulator_commit"],
        "model_revision": baseline_manifest["model_revision"],
        "evaluator_schema_version": EVALUATOR_SCHEMA,
        "implementation_revision": implementation_revision,
        "decisions": decisions,
        "evaluation": evaluation,
        "sha256": None,
    }
    checksum_payload = dict(report)
    checksum_payload.pop("sha256")
    report["sha256"] = canonical_json_hash(checksum_payload)
    _write_immutable_evaluation(Path(output), report)
    return report


def _independently_recompile_replay_roots(
    *, config, fitted, baseline_root, candidate_roots, active_artifacts,
    frozen_inputs, capture_budget, seed,
):
    names = (*COMPONENTS, "combined")
    if not isinstance(candidate_roots, Mapping) or set(candidate_roots) != set(names):
        raise ValueError("candidate roots must name every independent and combined variant")
    if not isinstance(active_artifacts, Mapping) or set(active_artifacts) != set(COMPONENTS):
        raise ValueError("evaluation artifacts must name every component")
    required_components = set()
    for name in names:
        if candidate_roots[name] is None:
            continue
        variant = "combined" if name == "combined" else _REPLAY_VARIANT_BY_COMPONENT[name]
        required_components.update(replay_variant_components(variant))
    supplied_components = {
        name for name, path in active_artifacts.items() if path is not None
    }
    if supplied_components != required_components:
        raise ValueError(
            "evaluation artifacts must exactly match supplied replay components"
        )

    published_baseline_files = _capture_replay_publication(
        baseline_root, label="baseline", budget=capture_budget
    )
    config_bytes = _read_pinned_regular_file(
        config, "evaluation config", budget=capture_budget
    )
    fitted_bytes = _read_pinned_regular_file(
        fitted, "evaluation fitted model", budget=capture_budget
    )
    artifact_bytes = {
        name: (
            None
            if active_artifacts[name] is None
            else _read_pinned_regular_file(
                active_artifacts[name],
                f"evaluation {name} artifact",
                budget=capture_budget,
            )
        )
        for name in COMPONENTS
    }
    _require_current_calibration_builder_revisions(artifact_bytes)
    with tempfile.TemporaryDirectory(prefix="v2-repeated-error-recompile-") as tmp:
        temporary = Path(tmp)
        pinned_frozen_root = _materialize_frozen_inputs(
            frozen_inputs, temporary / "frozen-repository"
        )
        authoritative_inventory = _load_authoritative_frozen_snapshots(
            pinned_frozen_root
        )
        published_baseline = _validate_captured_replay_publication(
            published_baseline_files,
            authoritative_inventory=authoritative_inventory,
        )
        if published_baseline["manifest"]["seed"] != seed:
            raise ValueError("baseline replay seed does not match evaluator seed")
        pinned_config = temporary / "config.yaml"
        pinned_fitted = temporary / "fitted.json"
        pinned_config.write_bytes(config_bytes)
        pinned_fitted.write_bytes(fitted_bytes)
        pinned_artifacts = {}
        for name, payload in artifact_bytes.items():
            if payload is None:
                pinned_artifacts[name] = None
                continue
            path = temporary / f"{name}.json"
            path.write_bytes(payload)
            pinned_artifacts[name] = path
        expected_baseline_root = temporary / "baseline"
        compile_repeated_error_replay(
            variant="baseline",
            config=pinned_config,
            fitted=pinned_fitted,
            frozen_pregame_root=pinned_frozen_root,
            active_artifacts={name: None for name in COMPONENTS},
            seed=seed,
            output_root=expected_baseline_root,
        )
        expected_baseline_files = _capture_replay_publication(
            expected_baseline_root,
            label="expected baseline",
            budget=capture_budget,
        )
        baseline = _validate_captured_replay_publication(
            expected_baseline_files,
            authoritative_inventory=authoritative_inventory,
        )
        _require_exact_replay_snapshot(
            published_baseline_files,
            expected_baseline_files,
            label="baseline",
        )
        loaded = {}
        for name in names:
            published_root = candidate_roots[name]
            if published_root is None:
                loaded[name] = None
                continue
            variant = "combined" if name == "combined" else _REPLAY_VARIANT_BY_COMPONENT[name]
            components = set(replay_variant_components(variant))
            variant_artifacts = {
                component: (
                    pinned_artifacts[component]
                    if component in components
                    else None
                )
                for component in COMPONENTS
            }
            expected_root = temporary / name
            compile_repeated_error_replay(
                variant=variant,
                config=pinned_config,
                fitted=pinned_fitted,
                frozen_pregame_root=pinned_frozen_root,
                active_artifacts=variant_artifacts,
                seed=seed,
                output_root=expected_root,
            )
            expected_files = _capture_replay_publication(
                expected_root,
                label=f"expected {name}",
                budget=capture_budget,
            )
            expected = _validate_captured_replay_publication(
                expected_files,
                authoritative_inventory=authoritative_inventory,
            )
            published_files = _capture_replay_publication(
                Path(published_root), label=name, budget=capture_budget
            )
            published = _validate_captured_replay_publication(
                published_files,
                authoritative_inventory=authoritative_inventory,
            )
            _validate_replay_pair(
                baseline["manifest"],
                published["manifest"],
                expected_variant=variant,
                expected_artifact_lineage=expected["manifest"][
                    "artifact_lineage"
                ],
            )
            _require_exact_replay_snapshot(
                published_files, expected_files, label=name
            )
            loaded[name] = expected
    return baseline, loaded, {
        "config_sha256": _bytes_hash(config_bytes),
        "fitted_sha256": _bytes_hash(fitted_bytes),
        "artifact_sha256": {
            name: None if payload is None else _bytes_hash(payload)
            for name, payload in artifact_bytes.items()
        },
    }


def _frozen_input_limits():
    return TreeReadLimits(
        max_file_bytes=_MAX_FROZEN_INPUT_FILE_BYTES,
        max_total_bytes=_MAX_FROZEN_INPUT_TOTAL_BYTES,
        max_members=_MAX_FROZEN_INPUT_MEMBERS,
        max_depth=_MAX_FROZEN_INPUT_DEPTH,
    )


def _capture_frozen_inputs(root, *, budget):
    root = Path(root).absolute()
    if root.name != "pregame" or root.parent.name != "data":
        raise ValueError("frozen pregame root must be <repository>/data/pregame")
    try:
        snapshot = read_pinned_tree(
            root,
            limits=_frozen_input_limits(),
            label="frozen pregame input",
            hook=_integrity_read_hook,
            budget=budget,
        )
    except SecureReadError as error:
        raise ValueError(str(error)) from error

    if any(
        PurePosixPath(relative).parts[-3:]
        == ("final", "v2-input", "manifest.json")
        for relative in snapshot.directories
    ):
        raise ValueError("frozen pregame manifest must be a regular file")
    repository_root = root.parents[1]
    repository_candidates = {}
    for relative, manifest_bytes in sorted(snapshot.files.items()):
        parts = PurePosixPath(relative).parts
        if len(parts) < 4 or parts[-3:] != ("final", "v2-input", "manifest.json"):
            continue
        try:
            manifest = json.loads(
                manifest_bytes,
                object_pairs_hook=_strict_json_pairs,
                parse_constant=_reject_json_constant,
            )
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
            raise ValueError("frozen pregame source manifest is invalid") from error
        sources = manifest.get("sources") if isinstance(manifest, Mapping) else None
        if type(sources) is not list:
            raise ValueError("frozen pregame source manifest is invalid")
        for source in sources:
            if not isinstance(source, Mapping) or type(source.get("path")) is not str:
                raise ValueError("frozen pregame source path is invalid")
            source_relative = _safe_materialization_relative(
                source["path"], label="frozen pregame source path"
            )
            source_name = source_relative.as_posix()
            # The complete frozen snapshot already pins and preserves every
            # manifest-parent-relative candidate, whether valid or corrupt.
            source_parts = source_relative.parts
            if source_parts[:2] == ("data", "pregame"):
                # This repository-relative candidate is also part of the one
                # pinned frozen-tree capture and needs no second path read.
                continue
            if source_name in repository_candidates:
                continue
            try:
                repository_candidates[source_name] = (
                    read_optional_pinned_regular_file_at(
                        repository_root,
                        source_name,
                        maximum=_MAX_FROZEN_INPUT_FILE_BYTES,
                        max_depth=_MAX_FROZEN_INPUT_DEPTH,
                        label=f"frozen pregame source {source_name!r}",
                        hook=_integrity_read_hook,
                        budget=budget,
                    )
                )
            except SecureReadError as error:
                raise ValueError(str(error)) from error
    return _CapturedFrozenInputs(
        snapshot=snapshot,
        source_files={
            name: payload
            for name, payload in repository_candidates.items()
            if payload is not None
        },
    )


def _materialize_frozen_inputs(captured, repository_root):
    repository_root = Path(repository_root)
    frozen_root = repository_root / "data" / "pregame"
    frozen_root.mkdir(parents=True)
    for relative in sorted(
        captured.snapshot.directories,
        key=lambda value: (len(PurePosixPath(value).parts), value),
    ):
        safe = _safe_materialization_relative(
            relative, label="captured frozen directory"
        )
        (frozen_root / Path(*safe.parts)).mkdir()
    for relative, payload in sorted(captured.snapshot.files.items()):
        safe = _safe_materialization_relative(
            relative, label="captured frozen member"
        )
        target = frozen_root / Path(*safe.parts)
        if not target.parent.is_dir() or target.exists():
            raise ValueError("captured frozen member cannot be materialized")
        target.write_bytes(payload)
    for relative, payload in sorted(captured.source_files.items()):
        safe = _safe_materialization_relative(
            relative, label="captured frozen source"
        )
        target = repository_root / Path(*safe.parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            raise ValueError("captured frozen source cannot be materialized")
        target.write_bytes(payload)
    return frozen_root


def _safe_materialization_relative(value, *, label):
    if type(value) is not str or not value or "\\" in value:
        raise ValueError(f"{label} is invalid")
    relative = PurePosixPath(value)
    windows = PureWindowsPath(value)
    if (
        relative.is_absolute()
        or windows.is_absolute()
        or windows.drive
        or ".." in relative.parts
    ):
        raise ValueError(f"{label} is invalid")
    canonical = tuple(
        part for part in value.split("/") if part not in {"", "."}
    )
    if not canonical:
        raise ValueError(f"{label} is invalid")
    return PurePosixPath(*canonical)


def _require_current_calibration_builder_revisions(artifacts):
    resolvers = {
        "first_five": first_five_calibration_builder_revision,
        "handoff": handoff_calibration_builder_revision,
        "run_conversion": run_conversion_calibration_builder_revision,
    }
    for component in COMPONENTS:
        snapshot = artifacts[component]
        if snapshot is None:
            continue
        try:
            artifact = json.loads(
                snapshot,
                object_pairs_hook=_strict_json_pairs,
                parse_constant=_reject_json_constant,
            )
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as error:
            raise ValueError(
                f"evaluation {component} artifact is invalid JSON"
            ) from error
        if not isinstance(artifact, Mapping):
            raise ValueError(f"evaluation {component} artifact must be an object")
        revision = artifact.get("implementation_revision")
        if type(revision) is not str or _GIT_COMMIT.fullmatch(revision) is None:
            raise ValueError(
                f"evaluation {component} artifact implementation_revision is invalid"
            )
        current = resolvers[component](require_clean=False)
        if revision != current:
            raise ValueError(
                f"evaluation {component} artifact implementation_revision "
                "does not match current builder revision"
            )


def _read_pinned_regular_file(path, label, *, budget=None):
    try:
        return _secure_read_pinned_regular_file(
            path,
            maximum=_MAX_EVALUATOR_INPUT_BYTES,
            label=label,
            hook=_integrity_read_hook,
            budget=budget,
        )
    except SecureReadError as error:
        raise ValueError(str(error)) from error


def _integrity_read_hook(stage, root, relative):
    """Deterministic test hook at immutable evaluator read boundaries."""


_REPLAY_PUBLICATION_MEMBERS = frozenset({"manifest.json", "rows.jsonl"})


def _replay_publication_limits():
    return TreeReadLimits(
        max_file_bytes=_MAX_REPLAY_PUBLICATION_FILE_BYTES,
        max_total_bytes=_MAX_REPLAY_PUBLICATION_TOTAL_BYTES,
        max_members=_MAX_REPLAY_PUBLICATION_MEMBERS,
        max_depth=_MAX_REPLAY_PUBLICATION_DEPTH,
    )


def _capture_replay_publication(root, *, label, budget=None):
    try:
        snapshot = read_pinned_tree(
            root,
            limits=_replay_publication_limits(),
            label=f"{label} replay publication",
            hook=_integrity_read_hook,
            budget=budget,
        )
    except SecureReadError as error:
        raise ValueError(str(error)) from error
    if (
        set(snapshot.files) != _REPLAY_PUBLICATION_MEMBERS
        or snapshot.directories
    ):
        raise ValueError(f"{label} replay publication members are invalid")
    return dict(snapshot.files)


def _validate_captured_replay_publication(files, *, authoritative_inventory):
    return _validate_replay_publication_bytes(
        files["manifest.json"],
        files["rows.jsonl"],
        authoritative_inventory=authoritative_inventory,
    )


def _require_exact_replay_snapshot(actual_files, expected_files, *, label):
    if (
        set(actual_files) != _REPLAY_PUBLICATION_MEMBERS
        or set(expected_files) != _REPLAY_PUBLICATION_MEMBERS
    ):
        raise ValueError(f"{label} replay publication members are invalid")
    for name in sorted(_REPLAY_PUBLICATION_MEMBERS):
        if actual_files[name] != expected_files[name]:
            raise ValueError(
                f"{label} replay differs from independent authoritative recompilation"
            )


def _require_exact_replay_publication(actual_root, expected_root, *, label):
    actual_files = _capture_replay_publication(actual_root, label=label)
    expected_files = _capture_replay_publication(
        expected_root, label=f"expected {label}"
    )
    _require_exact_replay_snapshot(actual_files, expected_files, label=label)


def _validate_replay_pair(
    baseline: Mapping[str, Any],
    candidate: Mapping[str, Any],
    *,
    expected_variant: str,
    expected_artifact_lineage: Mapping[str, Any],
) -> None:
    if candidate["variant"] != expected_variant:
        raise ValueError(f"candidate replay variant must be {expected_variant}")
    if tuple(candidate["active_components"]) != replay_variant_components(
        expected_variant
    ):
        raise ValueError("candidate replay component set is invalid")
    if candidate["paired_baseline_sha256"] != baseline["sha256"]:
        raise ValueError("candidate replay does not name the supplied paired baseline")
    for field in (
        "config_sha256",
        "fitted_sha256",
        "compiler_commit",
        "simulator_commit",
        "model_revision",
        "seed",
    ):
        if candidate[field] != baseline[field]:
            raise ValueError(f"candidate replay {field} does not match baseline")
    for component in candidate["active_components"]:
        lineage = candidate["artifact_lineage"].get(component)
        if not isinstance(lineage, Mapping):
            raise ValueError("candidate replay artifact lineage is missing")
        expected_lineage = expected_artifact_lineage.get(component)
        if not isinstance(expected_lineage, Mapping):
            raise ValueError("expected replay artifact lineage is missing")
        if (
            lineage.get("implementation_revision")
            != expected_lineage.get("implementation_revision")
        ):
            raise ValueError("candidate artifact implementation revision mismatch")


def _evaluate_component_root(
    *, component, baseline_rows, candidate_rows, official_rows, seed, resamples
):
    paired_rows = {}
    cohort_reports = {}
    for phase, bounds in (
        ("initial_validation", (_INITIAL_VALIDATION_START, _INITIAL_VALIDATION_END)),
        ("frozen_replay", (_FROZEN_REPLAY_START, _FROZEN_REPLAY_END)),
    ):
        baseline_phase = _rows_in_window(baseline_rows, *bounds)
        candidate_phase = _rows_in_window(candidate_rows, *bounds)
        official_phase = _rows_in_window(official_rows, *bounds)
        cohort = build_paired_cohort(
            baseline_phase, candidate_phase, official_phase, phase=phase
        )
        for pair in cohort["pairs"]:
            baseline_hash = pair["baseline"].get("sha256")
            paired_hash = pair["candidate"].get("paired_baseline_row_sha256")
            if paired_hash is not None and paired_hash != baseline_hash:
                raise ValueError("candidate replay row names the wrong baseline row")
        paired_rows[phase] = _component_metric_rows(component, cohort["pairs"])
        cohort_reports[phase] = {
            key: value for key, value in cohort.items() if key != "pairs"
        }
    evaluator = {
        "first_five": evaluate_first_five_acceptance,
        "handoff": evaluate_handoff_acceptance,
        "run_conversion": evaluate_conversion_acceptance,
    }[component]
    result = evaluator(
        paired_rows["initial_validation"],
        paired_rows["frozen_replay"],
        seed=seed,
        resamples=resamples,
    )
    exclusion_gates = {}
    exclusion_failure = False
    for phase, cohort in cohort_reports.items():
        gate = dict(cohort["candidate_exclusion_gate"])
        eligible = cohort["denominators"]["baseline_eligible_games"]
        if eligible == 0:
            gate["passed"] = None
        elif gate["passed"] is False:
            exclusion_failure = True
        exclusion_gates[phase] = gate
    result.setdefault("gates", {})["candidate_specific_exclusion"] = exclusion_gates
    if exclusion_failure:
        result["status"] = "failed"
    return result, cohort_reports


def _component_metric_rows(component, pairs):
    if component == "first_five":
        return [_first_five_metric_row(pair) for pair in pairs]
    if component == "handoff":
        return [
            row
            for pair in pairs
            for row in _handoff_metric_rows(pair)
        ]
    if component == "run_conversion":
        return [
            row
            for pair in pairs
            for row in _conversion_metric_rows(pair)
        ]
    raise ValueError("unknown calibration component")


def _first_five_metric_row(pair):
    baseline = pair["baseline"]
    candidate = pair["candidate"]
    official = pair["official"]
    baseline_product = _product_by_id(baseline, "first_five_total")
    candidate_product = _product_by_id(candidate, "first_five_total")
    line = _shared_product_value(baseline_product, candidate_product, "line")
    baseline_event = _selected_total_event(baseline_product)
    candidate_event = _selected_total_event(candidate_product)
    baseline_probability = _event_probability(baseline_product, baseline_event)
    candidate_probability = _event_probability(candidate_product, candidate_event)
    actual_first = official.get("actual_first_five_total")
    baseline_outcome = _selected_total_outcome(
        baseline_event, line=line, actual=actual_first
    )
    candidate_outcome = _selected_total_outcome(
        candidate_event, line=line, actual=actual_first
    )
    return {
        "game_id": pair["game_id"],
        "game_date": pair["game_date"],
        "baseline_row_sha256": baseline["sha256"],
        "candidate_row_sha256": candidate["sha256"],
        "baseline_first_five_total": baseline.get("scores", {}).get(
            "first_five_total_mean"
        ),
        "candidate_first_five_total": candidate.get("scores", {}).get(
            "first_five_total_mean"
        ),
        "actual_first_five_total": actual_first,
        "baseline_full_game_total": baseline.get("scores", {}).get(
            "full_game_total_mean"
        ),
        "candidate_full_game_total": candidate.get("scores", {}).get(
            "full_game_total_mean"
        ),
        "actual_full_game_total": official.get("actual_full_game_total"),
        "market_line": line,
        "baseline_selected_event": baseline_event,
        "candidate_selected_event": candidate_event,
        "baseline_selected_probability": baseline_probability,
        "candidate_selected_probability": candidate_probability,
        "baseline_selected_outcome": baseline_outcome,
        "candidate_selected_outcome": candidate_outcome,
        "feature_lineage": candidate.get("feature_lineage", ()),
        "authoritative_source_references": candidate.get("provenance", {}).get(
            "authoritative_source_references"
        ),
        "scheduled_first_pitch": candidate.get("scheduled_first_pitch"),
        "repeated_error_tags": official.get("repeated_error_tags", ()),
    }


def _handoff_metric_rows(pair):
    baseline = {row["team_id"]: row for row in pair["baseline"].get("handoff", ())}
    candidate = {row["team_id"]: row for row in pair["candidate"].get("handoff", ())}
    official = {
        row["team_id"]: row for row in pair["official"].get("handoff", ())
        if isinstance(row, Mapping) and type(row.get("team_id")) is str
    }
    rows = []
    for team_id in sorted(set(baseline) | set(candidate)):
        base = baseline.get(team_id, {})
        contender = candidate.get(team_id, {})
        result = official.get(team_id, {})
        rows.append({
            "game_id": pair["game_id"],
            "game_date": pair["game_date"],
            "team_id": team_id,
            "baseline_row_sha256": pair["baseline"]["sha256"],
            "candidate_row_sha256": pair["candidate"]["sha256"],
            "expected_starter_outs": _shared_product_value(
                base, contender, "expected_starter_outs"
            ),
            "actual_starter_outs": result.get("actual_starter_outs"),
            "baseline_bridge_mean": base.get("bridge_mean"),
            "candidate_bridge_mean": contender.get("bridge_mean"),
            "baseline_bridge_q90": base.get("bridge_q90"),
            "candidate_bridge_q90": contender.get("bridge_q90"),
            "actual_bridge_runs": result.get("actual_bridge_runs"),
            "baseline_late_draws_sha256": pair["baseline"].get(
                "late_draws_sha256"
            ),
            "candidate_late_draws_sha256": pair["candidate"].get(
                "late_draws_sha256"
            ),
        })
    return rows


def _conversion_metric_rows(pair):
    baseline = {
        row["product_id"]: row
        for row in pair["baseline"].get("market_products", ())
    }
    candidate = {
        row["product_id"]: row
        for row in pair["candidate"].get("market_products", ())
    }
    rows = []
    for product_id in sorted(set(baseline) | set(candidate)):
        base = baseline.get(product_id, {})
        contender = candidate.get(product_id, {})
        line = _shared_product_value(base, contender, "line")
        event = _shared_product_value(base, contender, "selected_event")
        outcome, non_push = _official_product_outcome(
            pair["official"], product_id, event, line
        )
        rows.append({
            "game_id": pair["game_id"],
            "game_date": pair["game_date"],
            "product_id": product_id,
            "baseline_row_sha256": pair["baseline"]["sha256"],
            "candidate_row_sha256": pair["candidate"]["sha256"],
            "response_active": contender.get("response_active"),
            "non_push": non_push,
            "baseline_priority_eligible": base.get(
                "priority_eligible_without_conversion"
            ),
            "candidate_retained": contender.get("retained"),
            "baseline_selected_probability": base.get("selected_probability"),
            "candidate_selected_probability": contender.get("selected_probability"),
            "baseline_raw_probabilities": base.get("probabilities"),
            "candidate_raw_probabilities": contender.get("probabilities"),
            "selected_outcome": outcome,
            "baseline_score_array_sha256": pair["baseline"].get(
                "score_array_sha256"
            ),
            "candidate_score_array_sha256": pair["candidate"].get(
                "score_array_sha256"
            ),
        })
    return rows


def _rows_in_window(rows, start, end):
    selected = []
    for row in rows:
        try:
            game_date = date.fromisoformat(str(row.get("game_date")))
        except ValueError as error:
            raise ValueError("replay game_date is invalid") from error
        if start <= game_date <= end:
            selected.append(row)
    return selected


def _product_by_id(row, product_id):
    matches = [
        product
        for product in row.get("market_products", ())
        if isinstance(product, Mapping) and product.get("product_id") == product_id
    ]
    if len(matches) > 1:
        raise ValueError("replay contains duplicate market product")
    return matches[0] if matches else None


def _shared_product_value(baseline, candidate, field):
    if not isinstance(baseline, Mapping) or not isinstance(candidate, Mapping):
        return None
    if field not in baseline or field not in candidate:
        return None
    left = baseline[field]
    right = candidate[field]
    if canonical_json_bytes({"value": left}) != canonical_json_bytes({"value": right}):
        raise ValueError(f"candidate replay changed immutable {field}")
    return left


def _event_probability(product, event):
    if not isinstance(product, Mapping):
        return None
    probabilities = product.get("probabilities")
    if isinstance(probabilities, Mapping) and event in probabilities:
        return probabilities[event]
    if product.get("selected_event") == event:
        return product.get("selected_probability")
    return None


def _selected_total_event(product):
    if not isinstance(product, Mapping):
        return None
    event = product.get("selected_event")
    return event if event in {"over", "under"} else None


def _selected_total_outcome(event, *, line, actual):
    if (
        event not in {"over", "under"}
        or not _finite_number(line)
        or not _finite_number(actual)
        or float(actual) == float(line)
    ):
        return None
    if event == "over":
        return int(float(actual) > float(line))
    return int(float(actual) < float(line))


def _official_product_outcome(official, product_id, event, line):
    score_key = "first_five_score" if product_id.startswith("first_five") else "final_score"
    score = official.get(score_key)
    if not isinstance(score, Mapping):
        return None, False
    home = score.get("home")
    away = score.get("away")
    if not _finite_number(home) or not _finite_number(away):
        return None, False
    home = float(home)
    away = float(away)
    if product_id.endswith("total"):
        if not _finite_number(line) or event not in {"over", "under"}:
            return None, False
        total = home + away
        if total == float(line):
            return None, False
        return int(total > float(line)) if event == "over" else int(total < float(line)), True
    if product_id == "full_game_side":
        if home == away or event not in {"home", "away"}:
            return None, False
        return int(home > away) if event == "home" else int(away > home), True
    if "handicap" in product_id:
        if not _finite_number(line) or type(event) is not str:
            return None, False
        home_team = official.get("home_team")
        away_team = official.get("away_team")
        if event == home_team:
            selected, opponent = home, away
        elif event == away_team:
            selected, opponent = away, home
        else:
            return None, False
        margin = selected + float(line) - opponent
        if margin == 0:
            return None, False
        return int(margin > 0), True
    return None, False


def _load_official_postgame_rows(root, *, budget=None):
    root = Path(root)
    root_snapshot = _read_official_tree(
        root,
        label="official postgame root",
        unavailable="official postgame root must be a real directory",
        budget=budget,
    )
    rows = []
    publications = []
    excluded_publications = []
    excluded_games = []
    publication_hashes = []
    seen = set()
    files = dict(root_snapshot.files)
    publication_names = sorted(
        relative
        for relative in root_snapshot.directories
        if "/" not in relative and f"{relative}/summary.json" in files
    )
    for publication_name in publication_names:
        prefix = f"{publication_name}/"
        publication_files = {
            name.removeprefix(prefix): payload
            for name, payload in files.items()
            if name.startswith(prefix)
        }
        snapshot, checksum_manifest_sha256 = (
            _verify_official_publication_files(
                publication_files,
                publication_name=publication_name,
            )
        )
        path = root / publication_name / "summary.json"
        source_hash = _bytes_hash(snapshot)
        publication_hashes.append(source_hash)
        try:
            summary = json.loads(
                snapshot,
                object_pairs_hook=_strict_json_pairs,
                parse_constant=_reject_json_constant,
            )
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ValueError(f"official summary is malformed: {path}") from error
        if (
            not isinstance(summary, Mapping)
            or summary.get("schema_version") != "kbo-postgame-review.v1"
            or not isinstance(summary.get("games"), list)
            or not {"schema_version", "game_date", "games"}.issubset(summary)
            or set(summary) - _OFFICIAL_SUMMARY_FIELDS
        ):
            raise ValueError(f"official summary games are invalid: {path}")
        game_date = str(summary.get("game_date", publication_name))
        date.fromisoformat(game_date)
        if game_date != publication_name:
            raise ValueError("official publication date identity mismatch")
        summary_tags = summary.get("repeated_error_candidates", ())
        if not isinstance(summary_tags, Sequence) or isinstance(
            summary_tags, (str, bytes)
        ):
            raise ValueError("official repeated-error tags are invalid")
        if any(type(tag) is not str or not tag for tag in summary_tags):
            raise ValueError("official repeated-error tags are invalid")
        summary_tags = list(summary_tags)
        publication_games = []
        for game in summary["games"]:
            if (
                not isinstance(game, Mapping)
                or "game_id" not in game
                or set(game) - _OFFICIAL_GAME_FIELDS
            ):
                raise ValueError("official summary game fields are invalid")
            game_id = game.get("game_id")
            if type(game_id) is not str or not game_id or game_id in seen:
                raise ValueError(
                    "official postgame game identity is invalid or duplicate"
                )
            if not game_id.startswith(game_date.replace("-", "") + "-"):
                raise ValueError("official postgame game date identity is invalid")
            seen.add(game_id)
            publication_games.append(game)
        publication_game_ids = sorted(
            str(game["game_id"]) for game in publication_games
        )
        publication_status = summary.get("audit_record_status")
        if publication_status != "FINAL":
            excluded_publications.append({
                "game_date": game_date,
                "publication_sha256": source_hash,
                "checksum_manifest_sha256": checksum_manifest_sha256,
                "game_ids": publication_game_ids,
                "excluded_game_ids": [],
                "reason": (
                    "publication_status_missing"
                    if publication_status is None
                    else "publication_status_not_final"
                ),
            })
            continue
        accepted_game_ids = []
        for game in publication_games:
            game_id = str(game["game_id"])
            official_status = game.get("official_status")
            if official_status != "FINAL":
                excluded_games.append({
                    "game_date": game_date,
                    "game_id": game_id,
                    "publication_sha256": source_hash,
                    "reason": (
                        "official_status_missing"
                        if official_status is None
                        else "official_status_not_final"
                    ),
                })
                continue
            accepted_game_ids.append(game_id)
            final_score = _official_score(game.get("final_score"))
            first_five_score = _official_score(game.get("first_five_score"))
            teams = _official_teams(game, game_id)
            tags = (
                list(summary_tags)
                if game_date in _REPEATED_ERROR_DIAGNOSTIC_DATES
                else []
            )
            game_tags = game.get("repeated_error_tags", ())
            if not isinstance(game_tags, Sequence) or isinstance(
                game_tags, (str, bytes)
            ) or any(type(tag) is not str or not tag for tag in game_tags):
                raise ValueError("official game repeated-error tags are invalid")
            tags.extend(game_tags)
            handoff = game.get("handoff", game.get("bridge_outcomes", ()))
            handoff = _official_handoff(handoff)
            row = {
                "game_id": game_id,
                "game_date": game_date,
                "home_team": teams["home"],
                "away_team": teams["away"],
                "final_score": final_score,
                "first_five_score": first_five_score,
                "actual_full_game_total": _score_total(final_score),
                "actual_first_five_total": _score_total(first_five_score),
                "handoff": handoff,
                "repeated_error_tags": sorted(set(tags)),
                "official_result_sha256": canonical_json_hash({
                    "source_sha256": source_hash,
                    "game": game,
                }),
            }
            rows.append(row)
        publications.append({
            "game_date": game_date,
            "publication_sha256": source_hash,
            "checksum_manifest_sha256": checksum_manifest_sha256,
            "game_ids": sorted(accepted_game_ids),
            "excluded_game_ids": sorted(
                set(publication_game_ids) - set(accepted_game_ids)
            ),
        })
    return rows, {
        "publications": publications,
        "publication_sha256": sorted(publication_hashes),
        "publication_count": len(publications) + len(excluded_publications),
        "game_count": len(rows),
        "excluded_publications": excluded_publications,
        "excluded_games": excluded_games,
        "excluded_publication_count": len(excluded_publications),
        "excluded_game_count": (
            sum(len(item["game_ids"]) for item in excluded_publications)
            + len(excluded_games)
        ),
    }


def _read_official_publication(root):
    root = Path(root)
    snapshot = _read_official_tree(
        root,
        label="official publication",
        unavailable="official publication root is invalid",
    )
    return _verify_official_publication_files(
        dict(snapshot.files),
        publication_name=root.name,
    )


def _read_official_tree(root, *, label, unavailable, budget=None):
    handle = None
    try:
        handle = open_root_handle(root)
    except (OSError, TrainingStoreError) as error:
        raise ValueError(unavailable) from error
    try:
        snapshot = read_pinned_tree_descriptor(
            handle.root_fd,
            root,
            limits=_official_tree_limits(),
            label=label,
            hook=_integrity_read_hook,
            budget=budget,
        )
        handle.verify()
        return snapshot
    except SecureReadError as error:
        raise ValueError(str(error)) from error
    except TrainingStoreError as error:
        raise ValueError(f"{label} changed while being read") from error
    finally:
        handle.close()


def _read_official_publication_fd(
    descriptor, *, publication_name, snapshot_root=None
):
    files = _read_publication_files(
        descriptor,
        snapshot_root=(
            Path(publication_name)
            if snapshot_root is None
            else Path(snapshot_root)
        ),
    )
    return _verify_official_publication_files(
        files,
        publication_name=publication_name,
    )


def _verify_official_publication_files(files, *, publication_name):
    files = dict(files)
    checksum_bytes = files.pop("SHA256SUMS", None)
    if checksum_bytes is None:
        raise ValueError("official publication checksum manifest is missing")
    try:
        lines = checksum_bytes.decode("ascii").splitlines()
    except UnicodeDecodeError as error:
        raise ValueError("official publication checksum manifest is invalid") from error
    declared = {}
    for line in lines:
        try:
            digest, raw_name = line.split("  ", 1)
        except ValueError as error:
            raise ValueError("official publication checksum manifest is invalid") from error
        name = raw_name[2:] if raw_name.startswith("./") else raw_name
        declared_path = Path(name)
        parts = declared_path.parts
        if publication_name in parts:
            relative = Path(*parts[parts.index(publication_name) + 1 :])
        else:
            relative = Path(name)
        normalized_name = relative.as_posix()
        if (
            re.fullmatch(r"[0-9a-f]{64}", digest) is None
            or not normalized_name
            or declared_path.is_absolute()
            or relative.is_absolute()
            or ".." in relative.parts
            or normalized_name in declared
        ):
            raise ValueError("official publication checksum manifest is invalid")
        declared[normalized_name] = digest
    actual = {
        name: hashlib.sha256(payload).hexdigest()
        for name, payload in sorted(files.items())
    }
    if declared != actual or "summary.json" not in declared:
        raise ValueError("official publication checksum verification failed")
    return (
        files["summary.json"],
        _bytes_hash(checksum_bytes),
    )


def _read_publication_files(directory_fd, prefix="", *, snapshot_root=Path(".")):
    try:
        snapshot = read_pinned_tree_descriptor(
            directory_fd,
            snapshot_root,
            limits=_official_tree_limits(),
            label="official publication",
            hook=_integrity_read_hook,
        )
    except SecureReadError as error:
        raise ValueError(str(error)) from error
    if not prefix:
        return dict(snapshot.files)
    return {
        f"{prefix}/{name}": payload
        for name, payload in snapshot.files.items()
    }


def _official_tree_limits():
    return TreeReadLimits(
        max_file_bytes=_MAX_OFFICIAL_PUBLICATION_FILE_BYTES,
        max_total_bytes=_MAX_OFFICIAL_PUBLICATION_TOTAL_BYTES,
        max_members=_MAX_OFFICIAL_PUBLICATION_MEMBERS,
        max_depth=_MAX_OFFICIAL_PUBLICATION_DEPTH,
    )


def _strict_json_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _reject_json_constant(value):
    raise ValueError(f"non-finite JSON number: {value}")


def _official_handoff(value):
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        raise ValueError("official handoff must be a list")
    result = []
    teams = set()
    for raw in value:
        if not isinstance(raw, Mapping) or set(raw) != {
            "team_id", "actual_starter_outs", "actual_bridge_runs"
        }:
            raise ValueError("official handoff fields are invalid")
        team_id = raw["team_id"]
        if type(team_id) is not str or not team_id or team_id in teams:
            raise ValueError("official handoff team identity is invalid")
        teams.add(team_id)
        starter_outs = raw["actual_starter_outs"]
        bridge_runs = raw["actual_bridge_runs"]
        if (
            type(starter_outs) is not int
            or not 0 <= starter_outs <= 27
            or type(bridge_runs) is not int
            or bridge_runs < 0
        ):
            raise ValueError("official handoff values are invalid")
        result.append(dict(raw))
    return result


def _official_score(value):
    if value is None:
        return None
    if not isinstance(value, Mapping) or set(value) != {"home", "away"}:
        raise ValueError("official score fields are invalid")
    if any(type(value[side]) is not int or value[side] < 0 for side in ("home", "away")):
        raise ValueError("official score values are invalid")
    return {"home": value["home"], "away": value["away"]}


def _score_total(value):
    if value is None:
        return None
    return float(value["home"]) + float(value["away"])


def _official_teams(game, game_id):
    home = game.get("home_team", game.get("home"))
    away = game.get("away_team", game.get("away"))
    if (
        game.get("home_team", home) != home
        or game.get("away_team", away) != away
    ):
        raise ValueError("official team aliases disagree")
    if type(home) is str and home and type(away) is str and away:
        if home == away:
            raise ValueError("official teams must be distinct")
        return {"home": home, "away": away}
    parts = game_id.split("-")
    if len(parts) < 3 or not parts[-1] or not parts[-2]:
        return {"home": None, "away": None}
    return {"home": parts[-1], "away": parts[-2]}


def _acceptance_decision(result, artifact_sha256):
    return {
        "status": result["status"],
        "artifact_sha256": artifact_sha256,
        "metrics_sha256": canonical_json_hash(result),
    }


def _deferred_component_result(component, reason):
    return {
        "component": component,
        "status": "deferred",
        "reason": reason,
    }


def _replay_root_lineage(manifest):
    return {
        "variant": manifest["variant"],
        "sha256": manifest["sha256"],
        "rows_file_sha256": manifest["rows_file_sha256"],
        "snapshot_identity_sha256": manifest["snapshot_identity_sha256"],
        "config_sha256": manifest["config_sha256"],
        "fitted_sha256": manifest["fitted_sha256"],
        "compiler_commit": manifest["compiler_commit"],
        "simulator_commit": manifest["simulator_commit"],
        "model_revision": manifest["model_revision"],
        "seed": manifest["seed"],
        "artifact_lineage": manifest["artifact_lineage"],
        "candidate_n": manifest["candidate_n"],
        "eligible_n": manifest["eligible_n"],
        "excluded_n": manifest["excluded_n"],
        "exclusions": manifest["exclusions"],
        "rows": manifest["rows"],
    }


def _evaluator_revision():
    root = Path(__file__).resolve().parents[2]
    try:
        revision = subprocess.run(
            [
                "git", "log", "-1", "--format=%H", "--",
                str(Path(__file__).resolve().relative_to(root)),
            ],
            cwd=root,
            text=True,
            capture_output=True,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        raise ValueError(
            "cannot determine authoritative evaluator revision"
        ) from error
    if re.fullmatch(r"[0-9a-f]{40}", revision) is None:
        raise ValueError("authoritative evaluator revision is invalid")
    return revision


def _bytes_hash(value):
    return "sha256:" + hashlib.sha256(value).hexdigest()


def _write_immutable_evaluation(path, report):
    payload = canonical_json_bytes(report) + b"\n"
    path, parent_fd = _open_output_parent(path, "acceptance output parent")
    temporary_name = None
    temporary_identity = None
    try:
        for _attempt in range(32):
            candidate = f".{path.name}.{secrets.token_hex(16)}.tmp"
            try:
                _write_fsynced_entry(parent_fd, candidate, payload)
            except FileExistsError:
                continue
            temporary_name = candidate
            temporary = _entry_metadata(parent_fd, temporary_name)
            temporary_identity = (temporary.st_dev, temporary.st_ino)
            break
        if temporary_name is None:
            raise FileExistsError("cannot allocate private acceptance temp file")

        existing = _entry_metadata(parent_fd, path.name)
        if existing is not None:
            existing_bytes, _identity = _read_regular_entry(
                parent_fd, path.name, "existing acceptance output"
            )
            if existing_bytes == payload:
                return
            raise FileExistsError(f"acceptance output already exists: {path}")

        try:
            os.link(
                temporary_name,
                path.name,
                src_dir_fd=parent_fd,
                dst_dir_fd=parent_fd,
                follow_symlinks=False,
            )
        except FileExistsError:
            existing_bytes, _identity = _read_regular_entry(
                parent_fd, path.name, "existing acceptance output"
            )
            if existing_bytes == payload:
                return
            raise FileExistsError(f"acceptance output already exists: {path}")

        published_bytes, published_identity = _read_regular_entry(
            parent_fd, path.name, "published acceptance output"
        )
        if (
            published_bytes != payload
            or published_identity != temporary_identity
        ):
            raise OSError("acceptance output checksum verification failed")
        os.fsync(parent_fd)
        _verify_pinned_directory_path(
            parent_fd, path.parent, "acceptance output parent"
        )
        final_bytes, final_identity = _read_regular_entry(
            parent_fd, path.name, "published acceptance output"
        )
        if final_bytes != payload or final_identity != temporary_identity:
            raise OSError("acceptance output changed during publication")
    finally:
        if temporary_name is not None and temporary_identity is not None:
            retained = _entry_metadata(parent_fd, temporary_name)
            if retained is not None and (retained.st_dev, retained.st_ino) == (
                temporary_identity
            ):
                os.unlink(temporary_name, dir_fd=parent_fd)
        os.close(parent_fd)


def evaluate_first_five_acceptance(
    initial_rows: Sequence[Mapping[str, Any]],
    replay_rows: Sequence[Mapping[str, Any]],
    *,
    seed: int,
    resamples: int = 2000,
) -> dict[str, Any]:
    """Evaluate every first-five implementation gate on both frozen phases."""

    _require_bootstrap_contract(seed, resamples)
    hindsight_fields = []
    for row in (*initial_rows, *replay_rows):
        hindsight_fields.extend(validate_pregame_feature_lineage(
            row.get("feature_lineage"),
            scheduled_first_pitch=row.get("scheduled_first_pitch"),
            authoritative_source_references=row.get(
                "authoritative_source_references"
            ),
        ))
    phases = {
        "initial_validation": _first_five_phase(
            initial_rows,
            phase="initial_validation",
            score_floor=100,
            market_floor=60,
            block_floor=30,
            seed=seed,
            resamples=resamples,
        ),
        "frozen_replay": _first_five_phase(
            replay_rows,
            phase="frozen_replay",
            score_floor=50,
            market_floor=30,
            block_floor=15,
            seed=seed,
            resamples=resamples,
        ),
    }
    lineage_gate = {
        "passed": not hindsight_fields,
        "hindsight_fields": sorted(set(hindsight_fields)),
    }
    floor_missing = any(
        not phase["floor_gate"]["passed"] for phase in phases.values()
    )
    metric_failure = any(
        any(gate["passed"] is not True for gate in phase["gates"].values())
        for phase in phases.values()
    )
    status = (
        "failed"
        if not lineage_gate["passed"]
        else "deferred"
        if floor_missing
        else "failed"
        if metric_failure
        else "passed"
    )
    return {
        "component": "first_five",
        "status": status,
        "phases": phases,
        "gates": {"pregame_feature_lineage": lineage_gate},
        "diagnostic_slices": {
            "repeated_error": {
                name: {
                    "row_count": sum(
                        1 for row in rows if row.get("repeated_error_tags")
                    ),
                    "acceptance_gate": False,
                }
                for name, rows in (
                    ("initial_validation", initial_rows),
                    ("frozen_replay", replay_rows),
                )
            }
        },
    }


def _first_five_phase(
    rows: Sequence[Mapping[str, Any]],
    *,
    phase: str,
    score_floor: int,
    market_floor: int,
    block_floor: int,
    seed: int,
    resamples: int,
) -> dict[str, Any]:
    score_rows = sorted(
        (row for row in rows if _has_first_five_scores(row)),
        key=lambda row: (str(row["game_date"]), str(row["game_id"])),
    )
    market_rows = [row for row in score_rows if _has_first_five_market(row)]
    score_identities = [_first_five_score_identity(row) for row in score_rows]
    market_identities = [
        {**_first_five_score_identity(row), "product_id": "first_five_total"}
        for row in market_rows
    ]
    floor_gate = {
        "passed": len(score_rows) >= score_floor and len(market_rows) >= market_floor,
        "required_score_rows": score_floor,
        "required_market_rows": market_floor,
        "actual_score_rows": len(score_rows),
        "actual_market_rows": len(market_rows),
    }
    blocks = []
    block_rows: list[list[Mapping[str, Any]]] = []
    if len(score_rows) >= 3 * block_floor:
        blocks = chronological_blocks(
            score_rows, block_count=3, minimum_rows=block_floor
        )
        by_id = defaultdict(list)
        for row in score_rows:
            by_id[str(row["game_id"])].append(row)
        for block in blocks:
            members = [
                item
                for game_id in block["game_ids"]
                for item in by_id[game_id]
            ]
            block_rows.append(members)
            member_ids = {str(row["game_id"]) for row in members}
            member_market = [
                row for row in market_rows if str(row["game_id"]) in member_ids
            ]
            block["denominators"] = {
                "score_rows": len(members),
                "market_rows": len(member_market),
            }
            block["score_row_identities"] = [
                _first_five_score_identity(row) for row in members
            ]
            block["market_row_identities"] = [
                {
                    **_first_five_score_identity(row),
                    "product_id": "first_five_total",
                }
                for row in member_market
            ]
            block["metrics"] = _first_five_metric_bundle(
                members,
                member_market,
                seed=seed,
                resamples=resamples,
            )

    metrics: dict[str, Any] = {
        **_first_five_metric_bundle(
            score_rows, market_rows, seed=seed, resamples=resamples
        ),
        "block_signed_bias": [
            {
                "index": index + 1,
                "candidate": _mean_or_none([
                    float(row["candidate_first_five_total"])
                    - float(row["actual_first_five_total"])
                    for row in members
                ]),
            }
            for index, members in enumerate(block_rows)
        ],
    }
    gates = {
        "absolute_signed_bias": _bounded_gate(
            metrics["signed_bias"]["candidate"], maximum=0.35, absolute=True
        ),
        "block_absolute_signed_bias": {
            "passed": (
                all(abs(item["candidate"]) <= 0.50 for item in metrics["block_signed_bias"])
                if len(metrics["block_signed_bias"]) == 3
                else None
            ),
            "maximum": 0.50,
        },
        "scoring_share_error": _bounded_gate(
            metrics["scoring_share_error"], maximum=0.05, absolute=True
        ),
        "first_five_mae_point_improvement": _comparison_gate(
            metrics["first_five_mae_delta"], strict=True
        ),
        "first_five_mae_upper_delta": _interval_upper_gate(
            metrics["first_five_mae_delta"], 0.05
        ),
        "first_five_brier_upper_delta": _interval_upper_gate(
            metrics["first_five_brier_delta"], 0.01
        ),
        "full_game_total_mae_upper_delta": _interval_upper_gate(
            metrics["full_game_total_mae_delta"], 0.10
        ),
        "five_bin_ece": _bounded_gate(
            metrics["five_bin_ece"]["candidate"], maximum=0.08
        ),
    }
    if not floor_gate["passed"]:
        gates = {name: {**gate, "passed": None} for name, gate in gates.items()}
    return {
        "phase": phase,
        "denominators": {
            "candidate_rows": len(rows),
            "score_rows": len(score_rows),
            "market_rows": len(market_rows),
            "excluded_score_rows": len(rows) - len(score_rows),
            "excluded_market_rows": len(score_rows) - len(market_rows),
        },
        "exclusion_reasons": {
            "score": _missing_reason_counts(rows, _has_first_five_scores, "score_fields_missing"),
            "market": _missing_reason_counts(score_rows, _has_first_five_market, "market_or_non_push_missing"),
        },
        "blocks": blocks,
        "score_row_identities": score_identities,
        "market_row_identities": market_identities,
        "floor_gate": floor_gate,
        "metrics": metrics,
        "gates": gates,
    }


def _first_five_score_identity(row):
    return {
        "game_id": str(row["game_id"]),
        "game_date": str(row["game_date"]),
        "baseline_row_sha256": str(row["baseline_row_sha256"]),
        "candidate_row_sha256": str(row["candidate_row_sha256"]),
    }


def _first_five_metric_bundle(score_rows, market_rows, *, seed, resamples):
    return {
        "signed_bias": {
            "candidate": _mean_or_none([
                float(row["candidate_first_five_total"])
                - float(row["actual_first_five_total"])
                for row in score_rows
            ]),
            "baseline": _mean_or_none([
                float(row["baseline_first_five_total"])
                - float(row["actual_first_five_total"])
                for row in score_rows
            ]),
        },
        "scoring_share_error": _first_five_share_error(score_rows),
        "first_five_mae_delta": _paired_loss_delta(
            score_rows,
            baseline_prediction="baseline_first_five_total",
            candidate_prediction="candidate_first_five_total",
            actual="actual_first_five_total",
            seed=seed,
            resamples=resamples,
        ),
        "first_five_brier_delta": _paired_brier_delta(
            market_rows, seed=seed, resamples=resamples
        ),
        "full_game_total_mae_delta": _paired_loss_delta(
            score_rows,
            baseline_prediction="baseline_full_game_total",
            candidate_prediction="candidate_full_game_total",
            actual="actual_full_game_total",
            seed=seed,
            resamples=resamples,
        ),
        "five_bin_ece": {
            "candidate": _five_bin_ece(market_rows, "candidate_selected_probability"),
            "baseline": _five_bin_ece(market_rows, "baseline_selected_probability"),
            "bins": [[0.0, 0.2], [0.2, 0.4], [0.4, 0.6], [0.6, 0.8], [0.8, 1.0]],
        },
        "selection_share": _selection_share(market_rows),
    }


def evaluate_handoff_acceptance(
    initial_rows: Sequence[Mapping[str, Any]],
    replay_rows: Sequence[Mapping[str, Any]],
    *,
    seed: int,
    resamples: int = 2000,
) -> dict[str, Any]:
    """Evaluate early-exit bridge residual quality and RNG isolation."""

    _require_bootstrap_contract(seed, resamples)
    phases = {
        "initial_validation": _handoff_phase(
            initial_rows, minimum_games=40, minimum_teams=5,
            minimum_rows=None,
            seed=seed, resamples=resamples,
        ),
        "frozen_replay": _handoff_phase(
            replay_rows, minimum_games=None, minimum_teams=1,
            minimum_rows=20,
            seed=seed, resamples=resamples,
        ),
    }
    all_rows = (*initial_rows, *replay_rows)
    late_mismatches = sum(
        row.get("baseline_late_draws_sha256")
        != row.get("candidate_late_draws_sha256")
        for row in all_rows
    )
    late_identity = late_mismatches == 0
    floor_missing = any(
        not value["floor_gate"]["passed"] for value in phases.values()
    )
    metric_failure = any(
        any(gate["passed"] is not True for gate in phase["gates"].values())
        for phase in phases.values()
    )
    status = (
        "failed"
        if not late_identity
        else "deferred"
        if floor_missing
        else "failed"
        if metric_failure
        else "passed"
    )
    return {
        "component": "handoff",
        "status": status,
        "phases": phases,
        "gates": {
            "late_draw_byte_identity": {
                "passed": late_identity,
                "compared_rows": len(all_rows),
                "mismatch_rows": late_mismatches,
            }
        },
    }


def _handoff_phase(
    rows, *, minimum_games, minimum_teams, minimum_rows, seed, resamples
):
    ordered = sorted(
        rows,
        key=lambda row: (
            str(row.get("game_date", "")), str(row.get("game_id", "")),
            str(row.get("team_id", "")),
        ),
    )
    eligible = [row for row in ordered if _eligible_handoff_row(row)]
    excluded = [row for row in ordered if not _eligible_handoff_row(row)]
    games = {str(row["game_id"]) for row in eligible}
    teams = {str(row["team_id"]) for row in eligible}
    floor = (
        (minimum_games is None or len(games) >= minimum_games)
        and (minimum_rows is None or len(eligible) >= minimum_rows)
        and len(teams) >= minimum_teams
    )
    delta = _paired_loss_delta(
        eligible,
        baseline_prediction="baseline_bridge_mean",
        candidate_prediction="candidate_bridge_mean",
        actual="actual_bridge_runs",
        seed=seed,
        resamples=resamples,
    )
    baseline_pinball = _mean_or_none([
        _pinball(float(row["actual_bridge_runs"]), float(row["baseline_bridge_q90"]), 0.9)
        for row in eligible
    ])
    candidate_pinball = _mean_or_none([
        _pinball(float(row["actual_bridge_runs"]), float(row["candidate_bridge_q90"]), 0.9)
        for row in eligible
    ])
    coverage = _mean_or_none([
        float(float(row["actual_bridge_runs"]) <= float(row["candidate_bridge_q90"]))
        for row in eligible
    ])
    metrics = {
        "bridge_mae_delta": delta,
        "q90_coverage": coverage,
        "q90_pinball": {"baseline": baseline_pinball, "candidate": candidate_pinball},
    }
    gates = {
        "bridge_mae_nonregression": _comparison_gate(delta, strict=False),
        "bridge_mae_upper_delta": _interval_upper_gate(delta, 0.10),
        "q90_coverage": {
            "passed": None if coverage is None else 0.85 <= coverage <= 0.95,
            "minimum": 0.85,
            "maximum": 0.95,
        },
        "q90_pinball_improvement": {
            "passed": (
                None
                if baseline_pinball is None or candidate_pinball is None
                else candidate_pinball < baseline_pinball
            )
        },
    }
    if not floor:
        gates = {name: {**gate, "passed": None} for name, gate in gates.items()}
    return {
        "population_identities": {
            "candidate_rows": [_handoff_population_identity(row) for row in ordered],
            "early_exit_rows": [_handoff_population_identity(row) for row in eligible],
            "excluded_rows": [_handoff_population_identity(row) for row in excluded],
        },
        "denominators": {
            "candidate_rows": len(ordered),
            "early_exit_games": len(games),
            "early_exit_rows": len(eligible),
            "represented_teams": len(teams),
        },
        "exclusion_reasons": {
            "not_early_exit_or_missing_bridge_label": len(excluded)
        },
        "floor_gate": {
            "passed": floor,
            "minimum_games": minimum_games,
            "minimum_rows": minimum_rows,
            "minimum_teams": minimum_teams,
        },
        "metrics": metrics,
        "gates": gates,
    }


def evaluate_conversion_acceptance(
    initial_rows: Sequence[Mapping[str, Any]],
    replay_rows: Sequence[Mapping[str, Any]],
    *,
    seed: int,
    resamples: int = 2000,
) -> dict[str, Any]:
    """Evaluate conversion gating as selective risk without score changes."""

    _require_bootstrap_contract(seed, resamples)
    phases = {
        "initial_validation": _conversion_phase(
            initial_rows, minimum_products=60, seed=seed, resamples=resamples
        ),
        "frozen_replay": _conversion_phase(
            replay_rows, minimum_products=30, seed=seed, resamples=resamples
        ),
    }
    all_rows = (*initial_rows, *replay_rows)
    probability_rows = [
        row for row in all_rows
        if row.get("response_active") is True
        and row.get("non_push") is True
        and _has_probability_outcome(row)
    ]
    probability_mismatches = sum(
        not _raw_probabilities_identical(row) for row in probability_rows
    )
    brier_mismatches = sum(
        _canonical_scalar(_brier_row(row, "baseline_selected_probability"))
        != _canonical_scalar(_brier_row(row, "candidate_selected_probability"))
        for row in probability_rows
    )
    score_mismatches = sum(
        row.get("baseline_score_array_sha256")
        != row.get("candidate_score_array_sha256")
        for row in all_rows
    )
    probabilities_identical = probability_mismatches == 0
    brier_values_identical = brier_mismatches == 0
    scores_identical = score_mismatches == 0
    floor_missing = any(
        not value["floor_gate"]["passed"] for value in phases.values()
    )
    invariant_failure = (
        not probabilities_identical
        or not brier_values_identical
        or not scores_identical
    )
    metric_failure = any(
        any(gate["passed"] is not True for gate in phase["gates"].values())
        for phase in phases.values()
    )
    status = (
        "failed"
        if invariant_failure
        else "deferred"
        if floor_missing
        else "failed"
        if metric_failure
        else "passed"
    )
    return {
        "component": "run_conversion",
        "status": status,
        "phases": phases,
        "gates": {
            "raw_probability_byte_identity": {
                "passed": probabilities_identical,
                "compared_rows": len(probability_rows),
                "mismatch_rows": probability_mismatches,
            },
            "per_product_brier_byte_identity": {
                "passed": brier_values_identical,
                "compared_rows": len(probability_rows),
                "mismatch_rows": brier_mismatches,
            },
            "score_array_byte_identity": {
                "passed": scores_identical,
                "compared_rows": len(all_rows),
                "mismatch_rows": score_mismatches,
            },
        },
    }


def _conversion_phase(rows, *, minimum_products, seed, resamples):
    rows = sorted(
        rows,
        key=lambda row: (
            str(row.get("game_date", "")), str(row.get("game_id", "")),
            str(row.get("product_id", "")),
        ),
    )
    active = [
        row for row in rows
        if row.get("response_active") is True
        and row.get("non_push") is True
        and _has_probability_outcome(row)
    ]
    complete = [
        row for row in active if row.get("baseline_priority_eligible") is True
    ]
    invalid_retention = [
        row for row in complete if type(row.get("candidate_retained")) is not bool
    ]
    retained = [row for row in complete if row.get("candidate_retained") is True]
    rejected = [row for row in complete if row.get("candidate_retained") is not True]
    inactive = [row for row in rows if row not in active]
    baseline_ineligible = [row for row in active if row not in complete]
    retention = len(retained) / len(complete) if complete else None
    baseline_errors = [_brier_row(row, "baseline_selected_probability") for row in complete]
    retained_errors = [_brier_row(row, "candidate_selected_probability") for row in retained]
    rejected_errors = [_brier_row(row, "candidate_selected_probability") for row in rejected]
    delta = _selective_brier_interval(
        complete, retained, seed=seed, resamples=resamples
    )
    metrics = {
        "retention": retention,
        "complete_baseline_brier": _mean_or_none(baseline_errors),
        "retained_brier": _mean_or_none(retained_errors),
        "rejected_brier": _mean_or_none(rejected_errors),
        "selective_brier_delta": delta,
        "overlap_games": len(
            {str(row["game_id"]) for row in complete}
            & {str(row["game_id"]) for row in retained}
        ),
    }
    floor = len(active) >= minimum_products
    gates = {
        "retention_partition": {
            "passed": (
                not invalid_retention
                and len(retained) + len(rejected) == len(complete)
            ),
            "invalid_boolean_rows": len(invalid_retention),
        },
        "retention": _bounded_gate(retention, minimum=0.60),
        "retained_brier_improvement": {
            "passed": (
                None
                if metrics["retained_brier"] is None
                or metrics["complete_baseline_brier"] is None
                else metrics["retained_brier"] < metrics["complete_baseline_brier"]
            )
        },
        "selective_brier_upper_delta": _interval_upper_gate(delta, 0.01),
        "rejected_brier_worse": {
            "passed": (
                None
                if metrics["rejected_brier"] is None or metrics["retained_brier"] is None
                else metrics["rejected_brier"] > metrics["retained_brier"]
            )
        },
    }
    if not floor:
        gates = {name: {**gate, "passed": None} for name, gate in gates.items()}
    return {
        "population_identities": {
            "candidate_products": [
                _conversion_population_identity(row) for row in rows
            ],
            "active_non_push": [
                _conversion_population_identity(row) for row in active
            ],
            "inactive_push_or_missing": [
                _conversion_population_identity(row) for row in inactive
            ],
            "complete_active_baseline": [
                _conversion_population_identity(row) for row in complete
            ],
            "baseline_priority_ineligible": [
                _conversion_population_identity(row) for row in baseline_ineligible
            ],
            "retained": [
                _conversion_population_identity(row) for row in retained
            ],
            "rejected": [
                _conversion_population_identity(row) for row in rejected
            ],
        },
        "denominators": {
            "candidate_products": len(rows),
            "active_non_push": len(active),
            "complete_active_baseline": len(complete),
            "complete_active_games": len(
                {str(row["game_id"]) for row in complete}
            ),
            "retained": len(retained),
            "retained_games": len(
                {str(row["game_id"]) for row in retained}
            ),
            "rejected": len(rejected),
        },
        "exclusion_reasons": {
            "inactive_push_or_missing": len(rows) - len(active),
            "baseline_priority_ineligible": len(active) - len(complete),
        },
        "floor_gate": {"passed": floor, "minimum_products": minimum_products},
        "metrics": metrics,
        "gates": gates,
    }


def _handoff_population_identity(row):
    return {
        "game_id": str(row["game_id"]),
        "game_date": str(row["game_date"]),
        "team_id": str(row["team_id"]),
        "baseline_row_sha256": str(row["baseline_row_sha256"]),
        "candidate_row_sha256": str(row["candidate_row_sha256"]),
        "baseline_late_draws_sha256": str(row["baseline_late_draws_sha256"]),
        "candidate_late_draws_sha256": str(row["candidate_late_draws_sha256"]),
    }


def _conversion_population_identity(row):
    has_outcome = _has_probability_outcome(row)
    return {
        "game_id": str(row["game_id"]),
        "game_date": str(row["game_date"]),
        "product_id": str(row["product_id"]),
        "baseline_row_sha256": str(row["baseline_row_sha256"]),
        "candidate_row_sha256": str(row["candidate_row_sha256"]),
        "baseline_raw_probability_sha256": canonical_json_hash({
            "value": row.get("baseline_raw_probabilities")
        }),
        "candidate_raw_probability_sha256": canonical_json_hash({
            "value": row.get("candidate_raw_probabilities")
        }),
        "baseline_brier_sha256": (
            canonical_json_hash({
                "value": _brier_row(row, "baseline_selected_probability")
            }) if has_outcome else None
        ),
        "candidate_brier_sha256": (
            canonical_json_hash({
                "value": _brier_row(row, "candidate_selected_probability")
            }) if has_outcome else None
        ),
        "baseline_score_array_sha256": str(
            row["baseline_score_array_sha256"]
        ),
        "candidate_score_array_sha256": str(
            row["candidate_score_array_sha256"]
        ),
    }


def _paired_loss_delta(
    rows, *, baseline_prediction, candidate_prediction, actual, seed, resamples
):
    if not rows:
        return None
    losses = [
        {
            "game_id": str(row["game_id"]),
            "baseline": abs(float(row[baseline_prediction]) - float(row[actual])),
            "candidate": abs(float(row[candidate_prediction]) - float(row[actual])),
        }
        for row in rows
    ]
    interval = paired_bootstrap_interval(
        losses,
        baseline_key="baseline",
        candidate_key="candidate",
        seed=seed,
        resamples=resamples,
    )
    return {
        "baseline": _mean_or_none([row["baseline"] for row in losses]),
        "candidate": _mean_or_none([row["candidate"] for row in losses]),
        "delta": interval["point_estimate"],
        "interval": interval,
    }


def _paired_brier_delta(rows, *, seed, resamples):
    if not rows:
        return None
    losses = [
        {
            "game_id": str(row["game_id"]),
            "baseline": _brier_row(
                row,
                "baseline_selected_probability",
                outcome_key="baseline_selected_outcome",
            ),
            "candidate": _brier_row(
                row,
                "candidate_selected_probability",
                outcome_key="candidate_selected_outcome",
            ),
        }
        for row in rows
    ]
    interval = paired_bootstrap_interval(
        losses,
        baseline_key="baseline",
        candidate_key="candidate",
        seed=seed,
        resamples=resamples,
    )
    return {
        "baseline": _mean_or_none([row["baseline"] for row in losses]),
        "candidate": _mean_or_none([row["candidate"] for row in losses]),
        "delta": interval["point_estimate"],
        "interval": interval,
    }


def _selective_brier_interval(complete, retained, *, seed, resamples):
    if not complete or not retained:
        return None
    _require_bootstrap_contract(seed, resamples)
    baseline_by_game = defaultdict(list)
    retained_by_game = defaultdict(list)
    for row in complete:
        baseline_by_game[str(row["game_id"])].append(
            _brier_row(row, "baseline_selected_probability")
        )
    for row in retained:
        retained_by_game[str(row["game_id"])].append(
            _brier_row(row, "candidate_selected_probability")
        )
    game_ids = sorted(baseline_by_game)
    retained_game_ids = sorted(retained_by_game)
    rng = random.Random(seed)
    estimates = []
    attempts = 0
    maximum_attempts = resamples * 20
    while len(estimates) < resamples and attempts < maximum_attempts:
        attempts += 1
        sampled = [rng.choice(game_ids) for _ in game_ids]
        baseline_values = [
            value for game_id in sampled for value in baseline_by_game[game_id]
        ]
        retained_values = [
            value for game_id in sampled for value in retained_by_game.get(game_id, ())
        ]
        if not retained_values:
            continue
        estimates.append(
            sum(retained_values) / len(retained_values)
            - sum(baseline_values) / len(baseline_values)
        )
    if len(estimates) != resamples:
        raise ValueError(
            "selective Brier bootstrap cannot produce 2000 retained resamples"
        )
    estimates.sort()
    point = (
        _mean_or_none([_brier_row(row, "candidate_selected_probability") for row in retained])
        - _mean_or_none([_brier_row(row, "baseline_selected_probability") for row in complete])
    )
    interval = {
        "point_estimate": point,
        "lower": _numeric_percentile(estimates, 0.025),
        "upper": _numeric_percentile(estimates, 0.975),
        "confidence_level": 0.95,
        "interval": "two_sided_percentile",
        "resamples": resamples,
        "effective_resamples": len(estimates),
        "attempted_resamples": attempts,
        "discarded_empty_retained": attempts - len(estimates),
        "maximum_attempts": maximum_attempts,
        "sampling_design": "paired_game_cluster_discard_empty_retained",
        "seed": seed,
        "resampling_unit": "game",
        "game_count": len(game_ids),
        "retained_game_count": len(retained_game_ids),
        "complete_row_count": len(complete),
        "retained_row_count": len(retained),
    }
    return {"delta": point, "interval": interval}


def _first_five_share_error(rows):
    if not rows:
        return None
    predicted_full = sum(float(row["candidate_full_game_total"]) for row in rows)
    actual_full = sum(float(row["actual_full_game_total"]) for row in rows)
    if predicted_full <= 0 or actual_full <= 0:
        return None
    predicted = sum(float(row["candidate_first_five_total"]) for row in rows) / predicted_full
    actual = sum(float(row["actual_first_five_total"]) for row in rows) / actual_full
    return abs(predicted - actual)


def _five_bin_ece(rows, probability_key):
    if not rows:
        return None
    total = len(rows)
    error = 0.0
    outcome_key = {
        "baseline_selected_probability": "baseline_selected_outcome",
        "candidate_selected_probability": "candidate_selected_outcome",
    }[probability_key]
    for index in range(5):
        lower = index / 5.0
        upper = (index + 1) / 5.0
        members = [
            row for row in rows
            if lower <= float(row[probability_key])
            and (float(row[probability_key]) < upper or index == 4)
        ]
        if members:
            predicted = sum(float(row[probability_key]) for row in members) / len(members)
            actual = sum(float(row[outcome_key]) for row in members) / len(members)
            error += len(members) / total * abs(predicted - actual)
    return error


def _selection_share(rows):
    if not rows:
        return {"over": None, "under": None, "acceptance_gate": False}
    over = sum(
        row.get("candidate_selected_event") == "over"
        for row in rows
    )
    return {
        "over": over / len(rows),
        "under": (len(rows) - over) / len(rows),
        "acceptance_gate": False,
    }


def _hindsight_lineage_fields(value):
    forbidden = (
        "postgame", "official_result", "official_first", "hindsight", "actual_",
        "final_score", "boxscore", "relay", "realized_", "outcome",
    )
    found = []

    def visit(item):
        if isinstance(item, Mapping):
            for key, nested in item.items():
                visit(str(key))
                visit(nested)
        elif isinstance(item, Sequence) and not isinstance(item, (str, bytes)):
            for nested in item:
                visit(nested)
        elif isinstance(item, str):
            lowered = item.lower()
            if any(token in lowered for token in forbidden):
                found.append(item)

    visit(value)
    return found


def _eligible_handoff_row(row):
    numeric = (
        "expected_starter_outs", "actual_starter_outs", "baseline_bridge_mean",
        "candidate_bridge_mean", "baseline_bridge_q90", "candidate_bridge_q90",
        "actual_bridge_runs",
    )
    if any(not _finite_number(row.get(name)) for name in numeric):
        return False
    return (
        float(row["expected_starter_outs"]) < 15
        or float(row["actual_starter_outs"]) < 15
    )


def _has_first_five_scores(row):
    return all(_finite_number(row.get(name)) for name in (
        "baseline_first_five_total", "candidate_first_five_total",
        "actual_first_five_total", "baseline_full_game_total",
        "candidate_full_game_total", "actual_full_game_total",
    )) and type(row.get("game_id")) is str and type(row.get("game_date")) is str


def _has_first_five_market(row):
    return (
        _finite_number(row.get("market_line"))
        and _finite_number(row.get("baseline_selected_probability"))
        and _finite_number(row.get("candidate_selected_probability"))
        and row.get("baseline_selected_outcome") in {0, 1}
        and row.get("candidate_selected_outcome") in {0, 1}
        and float(row["actual_first_five_total"]) != float(row["market_line"])
    )


def _has_probability_outcome(row):
    return (
        _finite_number(row.get("baseline_selected_probability"))
        and _finite_number(row.get("candidate_selected_probability"))
        and row.get("selected_outcome") in {0, 1}
    )


def _brier_row(row, probability_key, *, outcome_key="selected_outcome"):
    return (float(row[probability_key]) - float(row[outcome_key])) ** 2


def _pinball(actual, predicted, quantile):
    residual = actual - predicted
    return quantile * residual if residual >= 0 else (quantile - 1.0) * residual


def _comparison_gate(metric, *, strict):
    if metric is None:
        return {"passed": None}
    delta = metric["delta"]
    return {"passed": delta < 0 if strict else delta <= 0, "actual": delta}


def _interval_upper_gate(metric, maximum):
    if metric is None:
        return {"passed": None, "maximum": maximum}
    upper = metric["interval"]["upper"]
    return {"passed": upper <= maximum, "maximum": maximum, "actual": upper}


def _bounded_gate(value, *, minimum=None, maximum=None, absolute=False):
    if value is None:
        return {"passed": None, "minimum": minimum, "maximum": maximum}
    tested = abs(value) if absolute else value
    passed = (minimum is None or tested >= minimum) and (
        maximum is None or tested <= maximum
    )
    return {
        "passed": passed,
        "minimum": minimum,
        "maximum": maximum,
        "actual": value,
    }


def _mean_or_none(values):
    return None if not values else sum(values) / len(values)


def _finite_number(value):
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(float(value))
    )


def _canonical_scalar(value):
    try:
        return json.dumps(value, allow_nan=False, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError):
        return b"invalid"


def _raw_probabilities_identical(row):
    baseline = row.get("baseline_raw_probabilities")
    candidate = row.get("candidate_raw_probabilities")
    if not isinstance(baseline, Mapping) or not isinstance(candidate, Mapping):
        return False
    try:
        return (
            canonical_json_bytes({"value": baseline})
            == canonical_json_bytes({"value": candidate})
            and _canonical_scalar(row.get("baseline_selected_probability"))
            == _canonical_scalar(row.get("candidate_selected_probability"))
        )
    except ValueError:
        return False


def _numeric_percentile(values, quantile):
    position = (len(values) - 1) * quantile
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return float(values[lower])
    weight = position - lower
    return float(values[lower] * (1.0 - weight) + values[upper] * weight)


def _missing_reason_counts(rows, predicate, reason):
    count = sum(1 for row in rows if not predicate(row))
    return {} if count == 0 else {reason: count}


def _require_bootstrap_contract(seed, resamples):
    if type(seed) is not int or isinstance(seed, bool):
        raise ValueError("bootstrap seed must be an integer")
    if type(resamples) is not int or resamples != 2000:
        raise ValueError("acceptance requires exactly 2,000 bootstrap resamples")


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
    "evaluate_conversion_acceptance",
    "evaluate_first_five_acceptance",
    "evaluate_handoff_acceptance",
    "evaluate_repeated_error_replay_roots",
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
