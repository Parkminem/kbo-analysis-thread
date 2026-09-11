"""Threshold-only market evaluation for one immutable baseball simulation."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal, ROUND_HALF_EVEN
import hashlib
import json
import math
from pathlib import Path
import re
from typing import Any

from analysis_tools.model_v2.calibration_acceptance import (
    validate_lifecycle_proof,
)
from analysis_tools.model_v2.guardrail_labels import (
    FIRST_FIVE_TOTAL_CALIBRATION_PENDING_REASON,
)
from analysis_tools.model_v2.run_conversion_support import (
    RUN_CONVERSION_UNAVAILABLE_REASON,
    RunConversionSupportError,
    normalize_run_conversion_gate,
)
from analysis_tools.model_v2.simulation import (
    simulate_game,
    simulate_game_evaluation_trace,
)


class MarketThresholdError(ValueError):
    """A market threshold is missing, unsupported, or internally inconsistent."""


_SUPPORTED_HANDICAP = {-1.5, 1.5}
_MINIMUM_DRAW_COUNT = 10000
_LEGACY_PRIORITY_GUARDRAIL_FIELDS = frozenset(
    {
        "minimum_bullpen_confidence",
        "weak_under_edge_ceiling",
        "newcomer_max_outs",
        "newcomer_max_pitch_mix_opportunities",
    }
)
_CURRENT_PRIORITY_GUARDRAIL_FIELDS = _LEGACY_PRIORITY_GUARDRAIL_FIELDS | {
    "starter_survival_minimum_edge",
    "starter_uncertainty_threshold",
    "full_game_bullpen_tail_advantage",
    "late_bullpen_tail_risk_threshold",
}
_POLICY_GUARDRAIL_EVIDENCE_FIELDS = frozenset(
    {
        "bullpen_confidence",
        "bullpen_tail_risk",
        "run_conversion_gate",
        "starter_sample",
        "starter_collapse",
        "starter_survival",
    }
)
_DECISION_PROBABILITIES_KEY = "_decision_probabilities"
_DECISION_PROBABILITY_TOLERANCE = 1e-12
_PUBLIC_PROBABILITY_QUANTUM = Decimal("0.000001")
_HANDICAP_PROBABILITY_FIELDS = frozenset({"cover", "no_cover"})
_TOTAL_PROBABILITY_FIELDS = frozenset({"under", "over", "push"})
_DISPLAYED_HANDICAP_FIELDS = frozenset(
    {"team_id", "line", "selection_probability"}
)
_LEGACY_INTEGRATED_GUARDRAIL_REASONS = frozenset(
    {
        "weak_under_low_bullpen_confidence",
        "newcomer_starter_sample_gate",
        "run_conversion_gate_failed",
        RUN_CONVERSION_UNAVAILABLE_REASON,
    }
)
_GUARDRAIL_PRIORITY_BLOCK_REASONS = frozenset(
    {
        *_LEGACY_INTEGRATED_GUARDRAIL_REASONS,
        FIRST_FIVE_TOTAL_CALIBRATION_PENDING_REASON,
        "first_five_side_under_collapse_conflict",
        "run_conversion_gate_failed",
        RUN_CONVERSION_UNAVAILABLE_REASON,
        "starter_survival_uncertainty_gate",
        "weak_under_late_bullpen_tail_risk",
    }
)
_SIDE_PRIORITY_BLOCK_REASONS = frozenset(
    {
        "side_no_tie_probability_below_calibrated_minimum",
        "side_priority_calibration_pending",
        "side_priority_policy_missing",
        "side_win_probability_gap_below_calibrated_minimum",
        "v1_v2_direction_agreement_missing",
        "v1_v2_direction_disagreement",
    }
)
_KNOWN_PRIORITY_BLOCK_REASONS = frozenset(
    {
        *_LEGACY_INTEGRATED_GUARDRAIL_REASONS,
        FIRST_FIVE_TOTAL_CALIBRATION_PENDING_REASON,
        "first_five_side_under_collapse_conflict",
        "linked_side_priority_ineligible",
        "run_conversion_gate_failed",
        RUN_CONVERSION_UNAVAILABLE_REASON,
        "side_no_tie_probability_below_calibrated_minimum",
        "side_priority_calibration_pending",
        "side_priority_policy_missing",
        "side_win_probability_gap_below_calibrated_minimum",
        "starter_survival_uncertainty_gate",
        "v1_v2_direction_agreement_missing",
        "v1_v2_direction_disagreement",
        "weak_under_late_bullpen_tail_risk",
    }
)
_PUBLIC_PRODUCT_FIELDS = {
    "full_game_side": frozenset(
        {
            "available",
            "home_team",
            "away_team",
            "probabilities",
            "conditional_probabilities",
            "segment",
        }
    ),
    "full_game_handicap": frozenset(
        {
            "available",
            "team_id",
            "line",
            "probabilities",
            "segment",
            "displayed_selection",
        }
    ),
    "first_five_handicap": frozenset(
        {
            "available",
            "team_id",
            "line",
            "probabilities",
            "segment",
            "displayed_selection",
        }
    ),
    "full_game_total": frozenset({"available", "line", "probabilities"}),
    "first_five_total": frozenset({"available", "line", "probabilities"}),
}
_PUBLIC_PROBABILITY_TOLERANCE = 2e-6
_DRAW_PAYLOAD_ALIASES = ("draws", "draw_records", "simulated_draws")
_DRAW_SCORE_FIELDS = (
    "first_home",
    "first_away",
    "full_home",
    "full_away",
)
_VALIDATED_DRAW_ROWS_KEY = object()
_STABLE_ID = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9._:-]*[A-Za-z0-9])?$"
)
_STABLE_ID_MAX_LENGTH = 128
_BASEBALL_KEYS = (
    "home_team",
    "away_team",
    "home_starter",
    "away_starter",
    "home_offense",
    "away_offense",
    "bullpen",
    "context",
)


@dataclass(frozen=True)
class ThresholdSnapshot:
    """Normalized threshold values with source material kept outside products."""

    game_id: str | None = None
    full_game_total: float | None = None
    first_five_total: float | None = None
    full_game_handicap: dict[str, Any] | None = None
    first_five_handicap: dict[str, Any] | None = None
    moneyline: Mapping[str, Any] | None = None
    provenance: Mapping[str, Any] | None = None

    def __post_init__(self):
        object.__setattr__(self, "provenance", dict(self.provenance or {}))

    @property
    def total(self) -> float | None:
        """Compatibility alias for the full-game total used by projection callers."""

        return self.full_game_total

    def model_copy(self, *, update: Mapping[str, Any] | None = None, deep: bool = False):
        values = dict(update or {})
        if "total" in values and "full_game_total" not in values:
            values["full_game_total"] = values.pop("total")
        return replace(self, **values)

    def to_dict(self) -> dict[str, Any]:
        thresholds: dict[str, Any] = {}
        if self.full_game_total is not None:
            thresholds["full_game_total"] = self.full_game_total
        if self.first_five_total is not None:
            thresholds["first_five_total"] = self.first_five_total
        if self.full_game_handicap is not None:
            thresholds["full_game_handicap"] = dict(self.full_game_handicap)
        if self.first_five_handicap is not None:
            thresholds["first_five_handicap"] = dict(self.first_five_handicap)
        provenance = dict(self.provenance)
        if self.moneyline is not None:
            provenance["moneyline"] = _jsonable(self.moneyline)
        result = {
            "schema_version": "market-thresholds.v1",
            "game_id": self.game_id,
            "thresholds": thresholds,
            "provenance": _jsonable(provenance),
        }
        return result


@dataclass(frozen=True)
class ProjectionResult:
    """Baseball projection plus optional market evaluation and isolated provenance."""

    baseball_projection: Mapping[str, Any]
    market_evaluation: Mapping[str, Any]
    provenance: Mapping[str, Any]

    @property
    def baseball_projection_bytes(self) -> bytes:
        return _canonical_bytes(self.baseball_projection)

    @property
    def baseball_input_hash(self) -> str:
        return str(self.baseball_projection["baseball_input_hash"])

    @property
    def draw_hash(self) -> str:
        return str(self.baseball_projection["draw_hash"])

    @property
    def win_probability(self) -> float | None:
        product = self.market_evaluation.get("products", {}).get("full_game_side")
        if product:
            return product["probabilities"]["home"]
        return self.baseball_projection.get("winner_summary", {}).get("home_win_probability")

    @property
    def over_probability(self) -> float | None:
        product = self.market_evaluation.get("products", {}).get("full_game_total")
        return product["probabilities"]["over"] if product else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "baseball_projection": _jsonable(self.baseball_projection),
            "market_evaluation": _jsonable(self.market_evaluation),
            "provenance": _jsonable(self.provenance),
        }


def run_projection(
    pregame: Mapping[str, Any],
    fitted_model: Mapping[str, Any] | None = None,
    thresholds: Mapping[str, Any] | ThresholdSnapshot | None = None,
    *,
    priority_policy: Mapping[str, Any] | None = None,
    priority_context: Mapping[str, Any] | None = None,
    calibration_expected_lineage: Mapping[str, Any] | None = None,
    calibration_scheduled_first_pitch: Any = None,
    calibration_max_age_days: int | None = None,
    include_evaluation_trace: bool = False,
) -> ProjectionResult:
    """Run exactly one baseball simulation, then optionally translate thresholds."""

    if not isinstance(pregame, Mapping):
        raise TypeError("pregame must be a mapping")
    if type(include_evaluation_trace) is not bool:
        raise TypeError("include_evaluation_trace must be boolean")
    _validate_optional_feature_schema(pregame, fitted_model)
    payload = _allowlisted_simulation_payload(pregame)
    simulation = (
        simulate_game_evaluation_trace(payload)
        if include_evaluation_trace
        else simulate_game(payload)
    )
    snapshot = normalize_thresholds(thresholds) if thresholds is not None else None
    if snapshot is None or not _has_threshold_values(snapshot):
        _validated_guardrail_context(
            priority_context,
            expected_lineage=calibration_expected_lineage,
            scheduled_first_pitch=calibration_scheduled_first_pitch,
            max_age_days=calibration_max_age_days,
        )
        evaluation = unavailable_market(
            "thresholds_unavailable",
            _unavailable_products(snapshot or ThresholdSnapshot()),
        )
        provenance = dict(snapshot.provenance) if snapshot else {}
    else:
        evaluation = translate_thresholds(
            simulation.to_dict(),
            snapshot,
            priority_policy=priority_policy,
            priority_context=priority_context,
            calibration_expected_lineage=calibration_expected_lineage,
            calibration_scheduled_first_pitch=calibration_scheduled_first_pitch,
            calibration_max_age_days=calibration_max_age_days,
        )
        provenance = dict(snapshot.provenance)
    return ProjectionResult(simulation.to_dict(), evaluation, provenance)


project = run_projection


def translate_thresholds(
    simulation: Mapping[str, Any],
    thresholds: Mapping[str, Any] | ThresholdSnapshot,
    *,
    priority_policy: Mapping[str, Any] | None = None,
    priority_context: Mapping[str, Any] | None = None,
    calibration_expected_lineage: Mapping[str, Any] | None = None,
    calibration_scheduled_first_pitch: Any = None,
    calibration_max_age_days: int | None = None,
) -> dict[str, Any]:
    """Translate only supplied exact thresholds using summaries from one simulation."""

    if not isinstance(simulation, Mapping) and not hasattr(simulation, "to_dict"):
        raise TypeError("simulation must be a mapping")
    if not isinstance(simulation, Mapping):
        simulation = simulation.to_dict()
    snapshot = normalize_thresholds(thresholds)
    _validate_snapshot(snapshot, simulation)
    guardrail_context = _validated_guardrail_context(
        priority_context,
        expected_lineage=calibration_expected_lineage,
        scheduled_first_pitch=calibration_scheduled_first_pitch,
        max_age_days=calibration_max_age_days,
    )
    products = _construct_market_products(simulation, snapshot)

    if not products:
        return unavailable_market(
            "no_supported_threshold_products",
            _unavailable_products(snapshot),
        )
    priorities, priority_blocks = _consistent_priorities(
        products,
        snapshot,
        priority_policy,
        priority_context,
        simulation,
        guardrail_context,
    )
    status = "available" if len(products) >= 2 else "partial"
    return {
        "status": status,
        "products": _public_products(products),
        "priorities": priorities,
        "priority_blocks": priority_blocks,
        "unavailable_products": _unavailable_products(snapshot, products),
        "data_quality": [] if priorities or "total" in "".join(products) else ["market_priority_unavailable"],
    }


def _construct_market_products(simulation, snapshot):
    products: dict[str, Any] = {}
    full_game = _mapping(simulation.get("full_game"))
    first_five = _mapping(simulation.get("first_five"))
    if snapshot.moneyline is not None or snapshot.provenance.get("side_team_id"):
        products["full_game_side"] = _side_product(simulation, full_game)
    if snapshot.full_game_handicap is not None:
        products["full_game_handicap"] = _handicap_product(
            simulation, snapshot.full_game_handicap, full_game, "full_game"
        )
    if snapshot.first_five_handicap is not None:
        products["first_five_handicap"] = _handicap_product(
            simulation, snapshot.first_five_handicap, first_five, "first_five"
        )
    if snapshot.full_game_total is not None:
        products["full_game_total"] = _total_product(
            _mapping(_mapping(simulation.get("score_summary")).get("full_game_total")),
            snapshot.full_game_total,
            [row["full_home"] + row["full_away"] for row in _draw_rows(simulation)],
        )
    if snapshot.first_five_total is not None:
        products["first_five_total"] = _total_product(
            _mapping(_mapping(simulation.get("score_summary")).get("first_five_total")),
            snapshot.first_five_total,
            [row["first_home"] + row["first_away"] for row in _draw_rows(simulation)],
        )
    return products


evaluate_market = translate_thresholds


def normalize_thresholds(
    thresholds: Mapping[str, Any] | ThresholdSnapshot,
) -> ThresholdSnapshot:
    if isinstance(thresholds, ThresholdSnapshot):
        return thresholds
    if not isinstance(thresholds, Mapping):
        raise TypeError("thresholds must be a mapping")
    values = _mapping(thresholds.get("thresholds")) or thresholds
    full_game_handicap = _normalize_handicap(values.get("full_game_handicap"), values)
    first_five_handicap = _normalize_handicap(values.get("first_five_handicap"), values)
    moneyline = values.get("moneyline")
    if moneyline is None:
        moneyline = thresholds.get("moneyline")
    if moneyline is None:
        provenance = thresholds.get("provenance", {})
        if isinstance(provenance, Mapping):
            moneyline = provenance.get("moneyline")
    provenance = dict(thresholds.get("provenance", {})) if isinstance(thresholds.get("provenance", {}), Mapping) else {}
    side = values.get("side")
    if isinstance(side, Mapping):
        provenance["side_team_id"] = side.get("team_id") or side.get("team")
    elif side is not None:
        provenance["side_team_id"] = side
    return ThresholdSnapshot(
        game_id=_text(thresholds.get("game_id")),
        full_game_total=_number_or_none(values.get("full_game_total", values.get("total"))),
        first_five_total=_number_or_none(values.get("first_five_total")),
        full_game_handicap=full_game_handicap,
        first_five_handicap=first_five_handicap,
        moneyline=dict(moneyline) if isinstance(moneyline, Mapping) else None,
        provenance=provenance,
    )


def unavailable_market(reason: str, products: Mapping[str, str] | None = None) -> dict[str, Any]:
    return {
        "status": "unavailable",
        "products": {},
        "priorities": [],
        "priority_blocks": [],
        "unavailable_products": dict(products or {}),
        "data_quality": [reason],
    }


def build_threshold_snapshot(
    market_snapshot: Mapping[str, Any],
    *,
    game_id: str | None = None,
    manual_totocan: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a content-addressed threshold snapshot without inventing products."""

    if not isinstance(market_snapshot, Mapping):
        raise TypeError("market snapshot must be a mapping")
    games = _mapping(market_snapshot.get("games"))
    if game_id is None:
        if len(games) != 1:
            raise MarketThresholdError("game_id is required when market snapshot has multiple games")
        game_id = next(iter(games))
    game = _mapping(games.get(game_id))
    if not game:
        raise MarketThresholdError(f"market game is unavailable: {game_id}")
    betman = _mapping(game.get("betman"))
    oddsportal = _mapping(game.get("oddsportal"))
    thresholds: dict[str, Any] = {}
    if isinstance(betman.get("full_game_total"), Mapping):
        thresholds["full_game_total"] = _number_or_none(betman["full_game_total"].get("line"))
    if isinstance(betman.get("first5_total"), Mapping):
        thresholds["first_five_total"] = _number_or_none(betman["first5_total"].get("line"))
    if manual_totocan:
        manual = _mapping(manual_totocan.get("thresholds")) or manual_totocan
        for key in ("full_game_total", "first_five_total"):
            if key not in thresholds and _number_or_none(manual.get(key)) is not None:
                thresholds[key] = _number_or_none(manual.get(key))
    asian = _mapping(oddsportal.get("asian_handicap_1_5"))
    handicap = _handicap_from_market(asian, game)
    if handicap is not None:
        thresholds["full_game_handicap"] = handicap
    moneyline = oddsportal.get("moneyline")
    provenance = {
        "sources": {
            "betman": _source_provenance(betman, market_snapshot),
            "oddsportal": _source_provenance(oddsportal, market_snapshot),
        },
        "fetched_at": _mapping(market_snapshot.get("metadata")).get("fetched_at"),
        "content_hash": canonical_json_hash(market_snapshot),
        "prices": _market_prices(betman, oddsportal),
    }
    if isinstance(moneyline, Mapping):
        provenance["moneyline"] = {
            key: value
            for key, value in moneyline.items()
            if key in {"home_odds", "away_odds", "favorite", "row_count"}
        }
    result: dict[str, Any] = {
        "schema_version": "market-thresholds.v1",
        "game_id": game_id,
        "thresholds": thresholds,
        "provenance": provenance,
    }
    return result


def write_threshold_snapshot(path: Path | str, payload: Mapping[str, Any]) -> Path:
    """Write a threshold snapshot immutably; identical content is idempotent."""

    target = Path(path)
    body = _jsonable(payload)
    provenance = dict(body.get("provenance", {}))
    provenance["snapshot_hash"] = _snapshot_hash(body)
    body["provenance"] = provenance
    encoded = _canonical_bytes(body)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        if target.read_bytes() != encoded:
            raise FileExistsError(f"threshold snapshot already contains different content: {target}")
        return target
    target.write_bytes(encoded)
    return target


def load_threshold_snapshot(path: Path | str) -> dict[str, Any]:
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise MarketThresholdError("threshold snapshot root must be an object")
    stored_hash = _mapping(payload.get("provenance")).get("snapshot_hash")
    if stored_hash is not None and stored_hash != _snapshot_hash(payload):
        raise MarketThresholdError("threshold snapshot content hash mismatch")
    normalize_thresholds(payload)
    return payload


def canonical_json_hash(value: Any) -> str:
    return "sha256:" + hashlib.sha256(_canonical_bytes(value)).hexdigest()


def _snapshot_hash(payload: Mapping[str, Any]) -> str:
    body = _jsonable(payload)
    provenance = dict(_mapping(body.get("provenance")))
    provenance["snapshot_hash"] = None
    body["provenance"] = provenance
    return canonical_json_hash(body)


def _allowlisted_simulation_payload(pregame: Mapping[str, Any]) -> dict[str, Any]:
    source = pregame.get("baseball_input", pregame)
    if not isinstance(source, Mapping):
        raise ValueError("baseball_input must be a mapping")
    baseball = {key: _jsonable(source[key]) for key in _BASEBALL_KEYS if key in source}
    first_five_calibration = source.get("first_five_calibration")
    if (
        isinstance(first_five_calibration, Mapping)
        and first_five_calibration.get("status") == "calibrated"
    ):
        baseball["first_five_calibration"] = _jsonable(first_five_calibration)
    return {
        "game_id": str(pregame.get("game_id", source.get("game_id", "unknown-game"))),
        "model_version": str(pregame.get("model_version", "unknown-model")),
        "config": _jsonable(pregame.get("config", {})),
        "baseball_input": baseball,
    }


def _validate_optional_feature_schema(pregame, fitted_model):
    if not isinstance(fitted_model, Mapping):
        return
    expected = pregame.get("feature_schema_hash")
    actual = fitted_model.get("feature_schema_hash")
    if expected is not None and actual is not None and expected != actual:
        raise MarketThresholdError("fitted feature-schema hash does not match pregame")


def _validate_snapshot(snapshot: ThresholdSnapshot, simulation: Mapping[str, Any]) -> None:
    for handicap, segment_name in (
        (snapshot.full_game_handicap, "full_game"),
        (snapshot.first_five_handicap, "first_five"),
    ):
        if handicap is None:
            continue
        line = _number_or_none(handicap.get("line"))
        if line not in _SUPPORTED_HANDICAP:
            raise MarketThresholdError("only exact -1.5 or +1.5 handicaps are supported")
        team_id = handicap.get("team_id")
        if not _is_canonical_stable_id(team_id):
            raise MarketThresholdError(
                "handicap threshold team_id must be a canonical StableId"
            )
        home_team, away_team = _handicap_segment_participants(
            simulation, segment_name
        )
        if team_id not in {home_team, away_team}:
            raise MarketThresholdError(
                "handicap threshold team must match the segment home or away team"
            )
    side = _text((snapshot.provenance or {}).get("side_team_id"))
    handicap_team = _text((snapshot.full_game_handicap or {}).get("team_id"))
    if side and handicap_team and side != handicap_team:
        raise MarketThresholdError("side and handicap priorities cannot select opposite teams")


def _side_product(simulation, segment):
    winner = _mapping(simulation.get("winner_summary"))
    draws = _draw_rows(simulation)
    if draws:
        home_wins = sum(row["full_home"] > row["full_away"] for row in draws)
        away_wins = sum(row["full_home"] < row["full_away"] for row in draws)
        ties = len(draws) - home_wins - away_wins
        probabilities = {
            "home": _round(home_wins / len(draws)),
            "away": _round(away_wins / len(draws)),
            "tie": _round(ties / len(draws)),
        }
    else:
        probabilities = {
            "home": _float(winner.get("home_win_probability")),
            "away": _float(winner.get("away_win_probability")),
            "tie": _float(winner.get("tie_probability")),
        }
    decisive_probability = probabilities["home"] + probabilities["away"]
    conditional = {
        "home": _round(probabilities["home"] / decisive_probability),
        "away": _round(probabilities["away"] / decisive_probability),
    } if decisive_probability > 0 else {"home": 0.5, "away": 0.5}
    return {
        "available": True,
        "home_team": segment.get("home_team", "HOME"),
        "away_team": segment.get("away_team", "AWAY"),
        "probabilities": probabilities,
        "conditional_probabilities": conditional,
        "segment": "full_game",
    }


def _handicap_segment_participants(simulation, segment_name):
    segment = simulation.get(segment_name)
    if not isinstance(segment, Mapping):
        raise MarketThresholdError(
            f"handicap requires a {segment_name} segment mapping"
        )
    home_team = segment.get("home_team")
    away_team = segment.get("away_team")
    if not all(
        _is_canonical_stable_id(team) for team in (home_team, away_team)
    ):
        raise MarketThresholdError(
            f"handicap {segment_name} participants must be canonical StableIds"
        )
    if home_team == away_team:
        raise MarketThresholdError(
            f"handicap {segment_name} participants must be distinct"
        )
    return home_team, away_team


def _is_canonical_stable_id(value):
    return (
        type(value) is str
        and len(value) <= _STABLE_ID_MAX_LENGTH
        and _STABLE_ID.fullmatch(value) is not None
    )


def _handicap_product(simulation, handicap, segment, segment_name):
    line = _float(handicap["line"])
    team_id = handicap["team_id"]
    home_id = segment["home_team"]
    margin = _mapping(simulation.get("margin_summary"))
    if segment_name == "first_five":
        first = _mapping(simulation.get("first_five"))
        mean = _float(_mapping(first.get("home", {})).get("mean")) - _float(_mapping(first.get("away", {})).get("mean"))
        stddev = math.sqrt(_float(_mapping(first.get("home", {})).get("stddev")) ** 2 + _float(_mapping(first.get("away", {})).get("stddev")) ** 2)
    else:
        mean = _float(margin.get("mean"))
        stddev = _stddev_from_percentiles(margin)
    direction = 1.0 if team_id == home_id else -1.0
    draws = _draw_rows(simulation)
    if draws:
        scores = (
            [(row["full_home"], row["full_away"]) for row in draws]
            if segment_name == "full_game"
            else [(row["first_home"], row["first_away"]) for row in draws]
        )
        probability = sum(
            ((home + line) > away if team_id == home_id else (away + line) > home)
            for home, away in scores
        ) / len(scores)
    else:
        probability = _normal_tail(mean * direction, stddev, -line)
    product = _with_decision_probabilities(
        {
            "available": True,
            "team_id": team_id,
            "line": line,
            "probabilities": {
                "cover": _round(probability),
                "no_cover": _round(1.0 - probability),
            },
            "segment": segment_name,
        },
        {
            "cover": probability,
            "no_cover": 1.0 - probability,
        },
        _HANDICAP_PROBABILITY_FIELDS,
    )
    displayed = _computed_handicap_selection(product, segment)
    product["displayed_selection"] = {
        "team_id": displayed["team_id"],
        "line": displayed["line"],
        "selection_probability": displayed["selection_probability"],
    }
    return product


def _total_product(summary, line, values=None):
    if not summary:
        raise MarketThresholdError("simulation is missing the requested total summary")
    if values:
        under = sum(value < line for value in values) / len(values)
        over = sum(value > line for value in values) / len(values)
        push = sum(value == line for value in values) / len(values)
        return _with_decision_probabilities(
            {
                "available": True,
                "line": line,
                "probabilities": {
                    "under": _round(under),
                    "over": _round(over),
                    "push": _round(push),
                },
            },
            {
                "under": under,
                "over": over,
                "push": push,
            },
            _TOTAL_PROBABILITY_FIELDS,
        )
    mean = _float(summary.get("mean"))
    stddev = _float(summary.get("stddev"))
    if abs(line - round(line)) < 1e-9:
        under = _normal_cdf(line - 0.5, mean, stddev)
        over = 1.0 - _normal_cdf(line + 0.5, mean, stddev)
        push = max(0.0, 1.0 - under - over)
    else:
        under = _normal_cdf(line, mean, stddev)
        over = 1.0 - under
        push = 0.0
    return _with_decision_probabilities(
        {
            "available": True,
            "line": line,
            "probabilities": {
                "under": _round(under),
                "over": _round(over),
                "push": _round(push),
            },
        },
        {
            "under": under,
            "over": over,
            "push": push,
        },
        _TOTAL_PROBABILITY_FIELDS,
    )


def _with_decision_probabilities(product, probabilities, expected_fields):
    product[_DECISION_PROBABILITIES_KEY] = dict(probabilities)
    _decision_probabilities(product, expected_fields)
    return product


def _decision_probabilities(product, expected_fields):
    public = product.get("probabilities")
    has_decision_metadata = _DECISION_PROBABILITIES_KEY in product
    decision = product.get(_DECISION_PROBABILITIES_KEY, public)
    for label, probabilities in (
        ("public product probabilities", public),
        ("decision probabilities", decision),
    ):
        if not isinstance(probabilities, Mapping) or set(probabilities) != set(
            expected_fields
        ):
            raise MarketThresholdError(
                f"{label} fields do not match the approved contract"
            )
        for field in expected_fields:
            _strict_contract_probability(
                probabilities[field], f"{label} {field}"
            )
    result = {
        field: float(decision[field])
        for field in expected_fields
    }
    if has_decision_metadata:
        if not _within_decision_tolerance(sum(result.values()), 1.0):
            raise MarketThresholdError(
                "decision probabilities must sum to one"
            )
        for field in expected_fields:
            if float(public[field]) != _round(result[field]):
                raise MarketThresholdError(
                    "public probabilities must match rounded decision probabilities"
                )
    return result


def _within_decision_tolerance(left, right):
    return abs(float(left) - float(right)) <= _DECISION_PROBABILITY_TOLERANCE


def _public_product(product):
    return {
        key: value
        for key, value in product.items()
        if key != _DECISION_PROBABILITIES_KEY
    }


def _public_products(products):
    return {
        name: _public_product(product)
        for name, product in products.items()
    }


def _consistent_priorities(
    products,
    snapshot,
    priority_policy,
    priority_context,
    simulation,
    guardrail_context,
):
    priorities = []
    blocks = []
    side = products.get("full_game_side")
    handicap = products.get("full_game_handicap")
    side_team = None
    side_is_eligible = False
    if side:
        probabilities = side["probabilities"]
        side_team = "home" if probabilities["home"] >= probabilities["away"] else "away"
        team_id = side["home_team"] if side_team == "home" else side["away_team"]
        side_blocks = _side_priority_blocks(
            side,
            side_team,
            team_id,
            priority_policy,
            priority_context,
        )
        if side_blocks:
            blocks.extend(side_blocks)
        else:
            side_is_eligible = True
            priorities.append({
                "kind": "side",
                "team_id": team_id,
                "probability": side["conditional_probabilities"][side_team],
                "raw_probability": probabilities[side_team],
            })
    if handicap and (
        side_team is None
        or handicap["team_id"] in {side["home_team"], side["away_team"]}
    ):
        selected_handicap = _displayed_handicap_selection(
            handicap, _mapping(simulation.get("full_game"))
        )
        selected_side_team = None
        if side_team is not None:
            selected_side_team = side[f"{side_team}_team"]
        pending_without_side = (
            side is None
            and isinstance(priority_policy, Mapping)
            and priority_policy.get("calibration_status") == "pending"
        )
        if (side is not None and not side_is_eligible) or pending_without_side:
            blocks.append(
                {
                    "kind": "handicap",
                    "team_id": selected_handicap["team_id"],
                    "line": selected_handicap["line"],
                    "reason": "linked_side_priority_ineligible",
                }
            )
        elif (
            selected_side_team is None
            or selected_handicap["team_id"] == selected_side_team
        ):
            priorities.append(
                {
                    "kind": "handicap",
                    "team_id": selected_handicap["team_id"],
                    "line": selected_handicap["line"],
                    "probability": selected_handicap["selection_probability"],
                }
            )
    blocks.extend(
        _approved_guardrail_blocks(products, simulation, guardrail_context)
    )
    return priorities, blocks


def _validated_guardrail_context(
    context,
    *,
    expected_lineage=None,
    scheduled_first_pitch=None,
    max_age_days=None,
):
    if not isinstance(context, Mapping):
        return None
    lifecycle = None
    if "calibration_lifecycle" in context:
        if (
            expected_lineage is None
            or scheduled_first_pitch is None
            or type(max_age_days) is not int
            or max_age_days < 0
        ):
            raise MarketThresholdError(
                "calibration lifecycle requires authoritative current inputs"
            )
        try:
            lifecycle = validate_lifecycle_proof(
                context["calibration_lifecycle"],
                expected=expected_lineage,
                scheduled_first_pitch=scheduled_first_pitch,
                max_age_days=max_age_days,
            )
        except ValueError as error:
            raise MarketThresholdError(str(error)) from error
    conversion = _conversion_gate_context(context)
    if (
        lifecycle is not None
        and conversion is not None
        and conversion["schema_version"] == "run-conversion-gate.v2"
        and conversion["status"] == "available"
        and lifecycle["states"]["run_conversion"]
        == "legacy_uncalibrated"
    ):
        raise MarketThresholdError(
            "available run-conversion gate requires its own passing lifecycle decision"
        )
    if (
        "priority_guardrails" not in context
        and _POLICY_GUARDRAIL_EVIDENCE_FIELDS.intersection(context)
    ):
        raise MarketThresholdError(
            "guardrail evidence requires priority_guardrails policy"
        )
    collapse = _starter_collapse_context(context)
    starter_survival = _starter_survival_context(context)
    bullpen_tail_risk = _bullpen_tail_risk_context(context)
    policy = _priority_guardrail_context(context)
    bullpen_confidence = None
    starter_sample = None
    if policy is not None:
        if (
            set(policy) == _LEGACY_PRIORITY_GUARDRAIL_FIELDS
            and (starter_survival is not None or bullpen_tail_risk is not None)
        ):
            raise MarketThresholdError(
                "legacy priority guardrail policy cannot use current-only evidence"
            )
        if (
            set(policy) == _CURRENT_PRIORITY_GUARDRAIL_FIELDS
            and (starter_survival is None or bullpen_tail_risk is None)
        ):
            raise MarketThresholdError(
                "current priority guardrail context requires exact starter "
                "survival and bullpen tail risk evidence"
            )
        bullpen_confidence = _bullpen_confidence_context(context)
        starter_sample = _starter_sample_context(context)
    return {
        "lifecycle": lifecycle,
        "conversion": conversion,
        "collapse": collapse,
        "starter_survival": starter_survival,
        "bullpen_tail_risk": bullpen_tail_risk,
        "policy": policy,
        "bullpen_confidence": bullpen_confidence,
        "starter_sample": starter_sample,
    }


def _approved_guardrail_blocks(products, simulation, context):
    blocks = []
    first_five_shadow = (
        context is not None
        and context["lifecycle"] is not None
        and context["lifecycle"]["states"]["first_five"]
        in {"shadow_monitoring", "promotion_eligible"}
    )
    if "first_five_total" in products and not first_five_shadow:
        blocks.append(
            {
                "kind": "total",
                "segment": "first_five",
                "reason": FIRST_FIVE_TOTAL_CALIBRATION_PENDING_REASON,
            }
        )
    if context is None:
        return blocks
    conversion = context["conversion"]
    if conversion is not None:
        full = _mapping(simulation.get("full_game"))
        first = _mapping(simulation.get("first_five"))
        blocks.extend(
            _conversion_gate_blocks(products, full, first, conversion)
        )
    collapse = context["collapse"]
    if collapse is not None:
        conflict = _first_five_under_conflict(products, simulation, collapse)
        if conflict is not None:
            blocks.append(conflict)
    starter_survival = context["starter_survival"]
    bullpen_tail_risk = context["bullpen_tail_risk"]
    policy = context["policy"]
    if policy is not None:
        bullpen_confidence = context["bullpen_confidence"]
        conflict = _weak_under_bullpen_conflict(
            products,
            policy,
            bullpen_confidence,
            bullpen_tail_risk,
        )
        if conflict is not None:
            blocks.append(conflict)
        if starter_survival is not None:
            blocks.extend(
                _starter_survival_blocks(
                    products,
                    simulation,
                    policy,
                    starter_survival,
                    bullpen_tail_risk,
                )
            )
        starter_sample = context["starter_sample"]
        if starter_sample is not None:
            blocks.extend(
                _newcomer_sample_blocks(
                    products, simulation, policy, starter_sample
                )
            )
    return blocks


def recompute_legacy_integrated_priority_blocks(
    market_evaluation: Mapping[str, Any],
    baseball_projection: Mapping[str, Any],
    priority_context: Mapping[str, Any],
) -> tuple[dict[str, Any], ...]:
    """Recompute report-integrated legacy blocks from current causal inputs."""

    if not isinstance(market_evaluation, Mapping):
        raise MarketThresholdError("market evaluation must be a mapping")
    if not isinstance(baseball_projection, Mapping):
        raise MarketThresholdError("baseball projection must be a mapping")
    products, simulation = _validated_integrated_market_envelope(
        market_evaluation,
        baseball_projection,
    )
    context = _validated_guardrail_context(priority_context)
    approved = _approved_guardrail_blocks(products, simulation, context)
    return tuple(
        block
        for block in approved
        if block["reason"] in _LEGACY_INTEGRATED_GUARDRAIL_REASONS
    )


def validated_integrated_market_evaluation(
    market_evaluation: Mapping[str, Any],
    baseball_projection: Mapping[str, Any],
    priority_context: Mapping[str, Any],
) -> tuple[dict[str, Any], ...]:
    """Validate the complete integrated market and return causal legacy blocks."""

    if not isinstance(market_evaluation, Mapping):
        raise MarketThresholdError("market evaluation must be a mapping")
    raw_rows = market_evaluation.get("priority_blocks")
    if (
        not isinstance(raw_rows, Sequence)
        or isinstance(raw_rows, (str, bytes, bytearray))
        or not all(isinstance(row, Mapping) for row in raw_rows)
    ):
        raise MarketThresholdError("market priority blocks must be a sequence")
    raw_hashes = []
    for row in raw_rows:
        reason = row.get("reason")
        if type(reason) is not str or reason not in _KNOWN_PRIORITY_BLOCK_REASONS:
            raise MarketThresholdError("market priority block reason is unsupported")
        raw_hashes.append(canonical_json_hash(row))
    if len(raw_hashes) != len(set(raw_hashes)):
        raise MarketThresholdError("market priority blocks must be duplicate-free")

    products, simulation = _validated_integrated_market_envelope(
        market_evaluation,
        baseball_projection,
    )
    context = _validated_guardrail_context(priority_context)
    approved_guardrails = tuple(
        _approved_guardrail_blocks(products, simulation, context)
    )
    supplied_guardrails = tuple(
        row
        for row in raw_rows
        if row["reason"] in _GUARDRAIL_PRIORITY_BLOCK_REASONS
    )
    if _block_hash_set(supplied_guardrails) != _block_hash_set(
        approved_guardrails
    ):
        raise MarketThresholdError(
            "supplied guardrail priority blocks do not match the complete causal set"
        )
    _validate_non_guard_priority_blocks(
        raw_rows,
        products,
        market_evaluation.get("priorities"),
    )

    approved = tuple(
        block
        for block in approved_guardrails
        if block["reason"] in _LEGACY_INTEGRATED_GUARDRAIL_REASONS
    )
    supplied = tuple(
        row
        for row in raw_rows
        if row["reason"] in _LEGACY_INTEGRATED_GUARDRAIL_REASONS
    )
    supplied_hashes = tuple(canonical_json_hash(row) for row in supplied)
    approved_hashes = tuple(canonical_json_hash(row) for row in approved)
    if (
        len(supplied_hashes) != len(set(supplied_hashes))
        or len(approved_hashes) != len(set(approved_hashes))
        or set(supplied_hashes) != set(approved_hashes)
    ):
        raise MarketThresholdError(
            "supplied legacy priority blocks do not match the complete causal set"
        )
    return tuple(dict(row) for row in supplied)


def validated_legacy_integrated_priority_blocks(
    market_evaluation: Mapping[str, Any],
    baseball_projection: Mapping[str, Any],
    priority_context: Mapping[str, Any],
) -> tuple[dict[str, Any], ...]:
    """Return supplied legacy blocks only when they are the complete causal set."""

    return validated_integrated_market_evaluation(
        market_evaluation,
        baseball_projection,
        priority_context,
    )


def _validated_integrated_market_envelope(market_evaluation, simulation):
    if market_evaluation.get("status") != "available":
        raise MarketThresholdError(
            "integrated priority filtering requires available market status"
        )
    products = _validated_public_guardrail_products(
        market_evaluation.get("products")
    )
    if len(products) < 2:
        raise MarketThresholdError(
            "available market must contain at least two products"
        )
    validated_inputs = _validated_integrated_projection_inputs(
        simulation, products
    )
    validated_simulation = _validated_newcomer_projection(
        validated_inputs, products
    )
    snapshot = _validated_market_threshold_snapshot(
        market_evaluation.get("threshold_snapshot"),
        validated_simulation,
        products,
    )
    try:
        expected_products = _public_products(
            _construct_market_products(validated_simulation, snapshot)
        )
    except ArithmeticError:
        raise MarketThresholdError(
            "integrated expected-product arithmetic is out of range"
        ) from None
    if canonical_json_hash(products) != canonical_json_hash(
        expected_products
    ):
        raise MarketThresholdError(
            "market products contradict the baseball projection"
        )
    provenance = market_evaluation.get("provenance")
    if not isinstance(provenance, Mapping) or dict(provenance) != dict(
        snapshot.provenance
    ):
        raise MarketThresholdError(
            "market provenance contradicts the threshold snapshot"
        )
    unavailable = market_evaluation.get("unavailable_products")
    expected_unavailable = _unavailable_products(snapshot, products)
    if not isinstance(unavailable, Mapping) or dict(unavailable) != expected_unavailable:
        raise MarketThresholdError(
            "market unavailable products contradict available products"
        )
    priorities = _validated_market_priorities(
        market_evaluation.get("priorities"), products
    )
    expected_quality = (
        []
        if priorities or "total" in "".join(products)
        else ["market_priority_unavailable"]
    )
    if market_evaluation.get("data_quality") != expected_quality:
        raise MarketThresholdError(
            "market data quality contradicts available products"
        )
    return products, validated_simulation


def _validated_market_threshold_snapshot(raw, simulation, products):
    if not isinstance(raw, Mapping):
        raise MarketThresholdError("market threshold snapshot must be a mapping")
    values = raw.get("thresholds", raw)
    if not isinstance(values, Mapping):
        raise MarketThresholdError("market threshold values must be a mapping")
    try:
        snapshot = normalize_thresholds(raw)
    except (TypeError, ValueError) as error:
        raise MarketThresholdError("market threshold snapshot is invalid") from error
    _validate_snapshot(snapshot, simulation)

    for name in ("full_game_total", "first_five_total"):
        if name in values:
            line = _strict_finite_number(values[name], f"{name} threshold")
            if line <= 0.0:
                raise MarketThresholdError(f"{name} threshold must be positive")
    for name in ("full_game_handicap", "first_five_handicap"):
        if name in values:
            handicap = values[name]
            if not isinstance(handicap, Mapping) or set(handicap) != {
                "team_id",
                "line",
            }:
                raise MarketThresholdError(
                    f"{name} threshold fields do not match the approved contract"
                )
            _strict_finite_number(handicap["line"], f"{name} threshold line")

    expected_products = set()
    if snapshot.moneyline is not None or snapshot.provenance.get("side_team_id"):
        expected_products.add("full_game_side")
    for name in (
        "full_game_handicap",
        "first_five_handicap",
        "full_game_total",
        "first_five_total",
    ):
        if getattr(snapshot, name) is not None:
            expected_products.add(name)
    if set(products) != expected_products:
        raise MarketThresholdError(
            "market products contradict the threshold snapshot"
        )

    for name in ("full_game_total", "first_five_total"):
        product = products.get(name)
        if product is not None and product["line"] != getattr(snapshot, name):
            raise MarketThresholdError(f"{name} line contradicts threshold snapshot")
    for name in ("full_game_handicap", "first_five_handicap"):
        product = products.get(name)
        threshold = getattr(snapshot, name)
        if product is not None and (
            product["team_id"] != threshold["team_id"]
            or product["line"] != float(threshold["line"])
        ):
            raise MarketThresholdError(
                f"{name} selection contradicts threshold snapshot"
            )
    side_team = snapshot.provenance.get("side_team_id")
    if side_team is not None:
        full = simulation["full_game"]
        if side_team not in {full["home_team"], full["away_team"]}:
            raise MarketThresholdError(
                "side threshold contradicts projection participants"
            )
    return snapshot


def _validated_market_priorities(raw, products):
    if (
        not isinstance(raw, Sequence)
        or isinstance(raw, (str, bytes, bytearray))
        or not all(isinstance(row, Mapping) for row in raw)
    ):
        raise MarketThresholdError("market priorities must be a sequence")
    hashes = [canonical_json_hash(row) for row in raw]
    if len(hashes) != len(set(hashes)):
        raise MarketThresholdError("market priorities must be duplicate-free")
    side = products.get("full_game_side")
    handicap = products.get("full_game_handicap")
    for row in raw:
        if row.get("kind") == "side" and set(row) == {
            "kind",
            "team_id",
            "probability",
            "raw_probability",
        } and side is not None:
            selected = _selected_product_side(side)
            if selected is None:
                raise MarketThresholdError("market side priority is ambiguous")
            team_id = side[f"{selected}_team"]
            expected = {
                "kind": "side",
                "team_id": team_id,
                "probability": side["conditional_probabilities"][selected],
                "raw_probability": side["probabilities"][selected],
            }
        elif row.get("kind") == "handicap" and set(row) == {
            "kind",
            "team_id",
            "line",
            "probability",
        } and handicap is not None:
            displayed = handicap["displayed_selection"]
            expected = {
                "kind": "handicap",
                "team_id": displayed["team_id"],
                "line": displayed["line"],
                "probability": displayed["selection_probability"],
            }
        else:
            raise MarketThresholdError("market priority row is unsupported")
        if canonical_json_hash(row) != canonical_json_hash(expected):
            raise MarketThresholdError("market priority row contradicts products")
    return tuple(raw)


def _block_hash_set(rows):
    hashes = tuple(canonical_json_hash(row) for row in rows)
    if len(hashes) != len(set(hashes)):
        raise MarketThresholdError("priority block set must be duplicate-free")
    return frozenset(hashes)


def _validate_non_guard_priority_blocks(raw_rows, products, priorities):
    rows = tuple(
        row
        for row in raw_rows
        if row["reason"] not in _GUARDRAIL_PRIORITY_BLOCK_REASONS
    )
    side = products.get("full_game_side")
    selected_side = _selected_product_side(side) if side is not None else None
    selected_team = (
        side[f"{selected_side}_team"]
        if side is not None and selected_side is not None
        else None
    )
    side_blocks = []
    linked_blocks = []
    for row in rows:
        reason = row["reason"]
        if reason in _SIDE_PRIORITY_BLOCK_REASONS:
            if (
                set(row) != {"kind", "team_id", "reason"}
                or row["kind"] != "side"
                or selected_team is None
                or row["team_id"] != selected_team
            ):
                raise MarketThresholdError(
                    "side priority block contradicts the side product"
                )
            side_blocks.append(row)
            continue
        if reason != "linked_side_priority_ineligible":
            raise MarketThresholdError("market priority block reason is unsupported")
        handicap = products.get("full_game_handicap")
        displayed = (
            handicap.get("displayed_selection")
            if isinstance(handicap, Mapping)
            else None
        )
        if (
            set(row) != {"kind", "team_id", "line", "reason"}
            or row["kind"] != "handicap"
            or not isinstance(displayed, Mapping)
            or row["team_id"] != displayed["team_id"]
            or row["line"] != displayed["line"]
        ):
            raise MarketThresholdError(
                "linked handicap block contradicts product eligibility"
            )
        linked_blocks.append(row)

    side_reasons = {row["reason"] for row in side_blocks}
    policy_missing = "side_priority_policy_missing"
    calibration_pending = "side_priority_calibration_pending"
    direction_reasons = {
        "v1_v2_direction_agreement_missing",
        "v1_v2_direction_disagreement",
    }
    if (
        policy_missing in side_reasons
        and side_reasons != {policy_missing}
    ) or (
        calibration_pending in side_reasons
        and side_reasons != {calibration_pending}
    ) or len(side_reasons & direction_reasons) > 1:
        raise MarketThresholdError(
            "side priority block reasons contradict producer policy state"
        )
    if side is not None and bool(linked_blocks) != bool(
        side_blocks and "full_game_handicap" in products
    ):
        raise MarketThresholdError(
            "linked handicap block contradicts side block collection"
        )
    if any(row.get("kind") == "side" for row in priorities) and side_blocks:
        raise MarketThresholdError(
            "side priority cannot coexist with a side priority block"
        )
    if any(row.get("kind") == "handicap" for row in priorities) and linked_blocks:
        raise MarketThresholdError(
            "handicap priority cannot coexist with a linked priority block"
        )


def _validated_public_guardrail_products(raw):
    if not isinstance(raw, Mapping):
        raise MarketThresholdError(
            "market evaluation products must be a mapping"
        )
    if any(type(name) is not str or name not in _PUBLIC_PRODUCT_FIELDS for name in raw):
        raise MarketThresholdError("market evaluation product is unsupported")
    products = {}
    for name, value in raw.items():
        expected_fields = _PUBLIC_PRODUCT_FIELDS[name]
        if not isinstance(value, Mapping) or set(value) != expected_fields:
            raise MarketThresholdError(
                f"{name} public fields do not match the approved contract"
            )
        if value["available"] is not True:
            raise MarketThresholdError(f"{name} must be available")
        product = dict(value)
        if name == "full_game_side":
            _validate_public_side_product(product)
        elif name.endswith("_handicap"):
            _validate_public_handicap_product(name, product)
        else:
            _validate_public_total_product(name, product)
        products[name] = product
    return products


def _validate_public_side_product(product):
    if (
        product["segment"] != "full_game"
        or not _is_canonical_stable_id(product["home_team"])
        or not _is_canonical_stable_id(product["away_team"])
        or product["home_team"] == product["away_team"]
    ):
        raise MarketThresholdError(
            "full_game_side participants or segment are invalid"
        )
    probabilities = _strict_public_probabilities(
        product["probabilities"],
        {"home", "away", "tie"},
        "full_game_side probabilities",
    )
    conditional = _strict_public_probabilities(
        product["conditional_probabilities"],
        {"home", "away"},
        "full_game_side conditional probabilities",
    )
    decisive = probabilities["home"] + probabilities["away"]
    if decisive <= 0.0:
        contradicts = conditional != {"home": 0.5, "away": 0.5}
    else:
        contradicts = any(
            abs(conditional[side] - probabilities[side] / decisive)
            > _PUBLIC_PROBABILITY_TOLERANCE
            for side in ("home", "away")
        )
    if contradicts:
        raise MarketThresholdError(
            "full_game_side conditional probabilities contradict raw probabilities"
        )


def _validate_public_handicap_product(name, product):
    expected_segment = (
        "first_five" if name == "first_five_handicap" else "full_game"
    )
    if (
        product["segment"] != expected_segment
        or not _is_canonical_stable_id(product["team_id"])
    ):
        raise MarketThresholdError(f"{name} team or segment is invalid")
    line = _strict_finite_number(product["line"], f"{name} line")
    if line not in _SUPPORTED_HANDICAP:
        raise MarketThresholdError(f"{name} line is unsupported")
    probabilities = _strict_public_probabilities(
        product["probabilities"],
        _HANDICAP_PROBABILITY_FIELDS,
        f"{name} probabilities",
    )
    displayed = product["displayed_selection"]
    if not isinstance(displayed, Mapping) or set(displayed) != _DISPLAYED_HANDICAP_FIELDS:
        raise MarketThresholdError(
            f"{name} displayed selection fields do not match the approved contract"
        )
    displayed_team = displayed["team_id"]
    displayed_line = _strict_finite_number(
        displayed["line"], f"{name} displayed line"
    )
    displayed_probability = _strict_contract_probability(
        displayed["selection_probability"],
        f"{name} displayed probability",
    )
    selects_stated_team = displayed_line == line
    selected_probability = (
        probabilities["cover"]
        if selects_stated_team
        else probabilities["no_cover"]
    )
    other_probability = (
        probabilities["no_cover"]
        if selects_stated_team
        else probabilities["cover"]
    )
    if (
        not _is_canonical_stable_id(displayed_team)
        or displayed_line not in {line, -line}
        or (selects_stated_team and displayed_team != product["team_id"])
        or (not selects_stated_team and displayed_team == product["team_id"])
        or selected_probability < other_probability
        or _round(displayed_probability)
        != _round(selected_probability)
        or displayed_probability < 0.5
        or (
            probabilities["cover"] == probabilities["no_cover"]
            and displayed_probability == 0.5
            and not selects_stated_team
        )
    ):
        raise MarketThresholdError(
            f"{name} displayed selection contradicts probabilities"
        )
    product["displayed_selection"] = dict(displayed)


def _validate_public_total_product(name, product):
    line = _strict_finite_number(product["line"], f"{name} line")
    if line <= 0.0:
        raise MarketThresholdError(f"{name} line must be positive")
    _strict_public_probabilities(
        product["probabilities"],
        _TOTAL_PROBABILITY_FIELDS,
        f"{name} probabilities",
    )


def _strict_public_probabilities(raw, fields, label):
    if not isinstance(raw, Mapping) or set(raw) != set(fields):
        raise MarketThresholdError(
            f"{label} fields do not match the approved contract"
        )
    values = {
        field: _strict_contract_probability(raw[field], f"{label} {field}")
        for field in fields
    }
    if abs(sum(values.values()) - 1.0) > _PUBLIC_PROBABILITY_TOLERANCE:
        raise MarketThresholdError(f"{label} must sum to one")
    return values


def _validated_integrated_projection_inputs(simulation, products):
    if not isinstance(simulation, Mapping):
        raise MarketThresholdError(
            "integrated baseball projection must be a mapping"
        )
    result = dict(simulation)
    rows, payload_supplied = _validated_projection_draw_rows(simulation)
    _validate_consumed_projection_summaries(result, products)
    if payload_supplied:
        for alias in _DRAW_PAYLOAD_ALIASES:
            result.pop(alias, None)
        result["draws"] = rows
        result[_VALIDATED_DRAW_ROWS_KEY] = tuple(rows)
        try:
            _validate_draw_summary_parity(result, products, rows)
        except ArithmeticError:
            raise MarketThresholdError(
                "projection draw arithmetic is out of range"
            ) from None
    return result


def _validated_projection_draw_rows(simulation):
    draw_count = simulation.get("draw_count")
    if "draw_count" in simulation and (
        type(draw_count) is not int or draw_count < _MINIMUM_DRAW_COUNT
    ):
        raise MarketThresholdError(
            "projection draw_count must be an integer of at least 10000"
        )

    nonempty = []
    for alias in _DRAW_PAYLOAD_ALIASES:
        if alias not in simulation:
            continue
        raw = simulation[alias]
        if not raw:
            continue
        if (
            not isinstance(raw, Sequence)
            or isinstance(raw, (str, bytes, bytearray))
        ):
            raise MarketThresholdError(
                f"projection draw payload {alias} must be a sequence"
            )
        nonempty.append((alias, raw))

    if not nonempty:
        return [], False
    if len(nonempty) > 1:
        raise MarketThresholdError(
            "projection draw payload aliases are ambiguous"
        )
    selected_alias, selected = nonempty[0]
    rows = [
        _validated_projection_draw_row(row, index, selected_alias)
        for index, row in enumerate(selected)
    ]
    if len(rows) < _MINIMUM_DRAW_COUNT:
        raise MarketThresholdError(
            "projection draw payload must contain at least 10000 rows"
        )
    if "draw_count" in simulation and draw_count != len(rows):
        raise MarketThresholdError(
            "projection draw payload length contradicts draw_count"
        )
    _validate_projection_draw_hash(simulation.get("draw_hash"), rows)
    return rows, True


def _validate_projection_draw_hash(raw_hash, rows):
    if (
        type(raw_hash) is not str
        or re.fullmatch(r"[0-9a-f]{64}", raw_hash) is None
    ):
        raise MarketThresholdError(
            "projection draw_hash must be lowercase SHA-256 hex"
        )
    records = [[row[field] for field in _DRAW_SCORE_FIELDS] for row in rows]
    encoded = json.dumps(
        records,
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    if hashlib.sha256(encoded).hexdigest() != raw_hash:
        raise MarketThresholdError(
            "projection draw_hash does not match draw payload"
        )


def _validated_projection_draw_row(raw, index, alias):
    if isinstance(raw, Mapping):
        if set(raw) == set(_DRAW_SCORE_FIELDS):
            values = [raw[field] for field in _DRAW_SCORE_FIELDS]
        elif set(raw) == {"first_five", "full_game"}:
            first = raw["first_five"]
            full = raw["full_game"]
            if (
                not isinstance(first, Mapping)
                or set(first) != {"home", "away"}
                or not isinstance(full, Mapping)
                or set(full) != {"home", "away"}
            ):
                raise MarketThresholdError(
                    f"projection draw payload {alias}[{index}] is malformed"
                )
            values = [
                first["home"],
                first["away"],
                full["home"],
                full["away"],
            ]
        else:
            raise MarketThresholdError(
                f"projection draw payload {alias}[{index}] is malformed"
            )
    elif (
        isinstance(raw, Sequence)
        and not isinstance(raw, (str, bytes, bytearray))
        and len(raw) == len(_DRAW_SCORE_FIELDS)
    ):
        values = list(raw)
    else:
        raise MarketThresholdError(
            f"projection draw payload {alias}[{index}] is malformed"
        )

    if any(type(value) is not int or value < 0 for value in values):
        raise MarketThresholdError(
            f"projection draw payload {alias}[{index}] scores must be nonnegative integers"
        )
    first_home, first_away, full_home, full_away = values
    if full_home < first_home or full_away < first_away:
        raise MarketThresholdError(
            f"projection draw payload {alias}[{index}] full-game scores "
            "must not be below first-five scores"
        )
    return dict(zip(_DRAW_SCORE_FIELDS, values))


def _validate_consumed_projection_summaries(simulation, products):
    if "full_game_side" in products:
        _strict_projection_probabilities(
            simulation.get("winner_summary"),
            "projection winner summary",
        )
    score_summary = simulation.get("score_summary")
    for product_name in ("full_game_total", "first_five_total"):
        if product_name not in products:
            continue
        if not isinstance(score_summary, Mapping):
            raise MarketThresholdError(
                f"projection {product_name} summary must be a mapping"
            )
        _strict_projection_mean_stddev(
            score_summary.get(product_name),
            f"projection {product_name} summary",
        )
    if "full_game_handicap" in products:
        _strict_projection_margin_summary(simulation.get("margin_summary"))
    if "first_five_handicap" in products:
        first = simulation.get("first_five")
        if not isinstance(first, Mapping):
            raise MarketThresholdError(
                "projection first_five summary must be a mapping"
            )
        for side in ("home", "away"):
            _strict_projection_mean_stddev(
                first.get(side),
                f"projection first_five {side} summary",
            )


def _strict_projection_probabilities(raw, label):
    if not isinstance(raw, Mapping):
        raise MarketThresholdError(f"{label} must be a mapping")
    fields = {
        "home": "home_win_probability",
        "away": "away_win_probability",
        "tie": "tie_probability",
    }
    values = {
        side: _strict_contract_probability(raw.get(field), f"{label} {side}")
        for side, field in fields.items()
    }
    if abs(sum(values.values()) - 1.0) > _PUBLIC_PROBABILITY_TOLERANCE:
        raise MarketThresholdError(f"{label} probabilities must sum to one")
    return values


def _strict_projection_mean_stddev(raw, label):
    if not isinstance(raw, Mapping):
        raise MarketThresholdError(f"{label} must be a mapping")
    return {
        "mean": _strict_finite_number(raw.get("mean"), f"{label} mean"),
        "stddev": _strict_nonnegative_number(
            raw.get("stddev"), f"{label} stddev"
        ),
    }


def _strict_projection_margin_summary(raw):
    label = "projection margin summary"
    if not isinstance(raw, Mapping):
        raise MarketThresholdError(f"{label} must be a mapping")
    result = {
        "mean": _strict_finite_number(raw.get("mean"), f"{label} mean")
    }
    direct = (raw.get("p10"), raw.get("p90"))
    percentiles = raw.get("percentiles")
    nested = (
        (percentiles.get("p10"), percentiles.get("p90"))
        if isinstance(percentiles, Mapping)
        else (None, None)
    )
    if "p10" in raw or "p90" in raw:
        spread = direct
        source = "percentiles"
    elif isinstance(percentiles, Mapping) and (
        "p10" in percentiles or "p90" in percentiles
    ):
        spread = nested
        source = "percentiles"
    elif "stddev" in raw:
        result["stddev"] = _strict_nonnegative_number(
            raw["stddev"], f"{label} stddev"
        )
        result["spread_source"] = "stddev"
        return result
    else:
        raise MarketThresholdError(
            f"{label} must provide p10/p90 or stddev"
        )
    p10 = _strict_finite_number(spread[0], f"{label} p10")
    p90 = _strict_finite_number(spread[1], f"{label} p90")
    if p90 < p10:
        raise MarketThresholdError(f"{label} p90 must not be below p10")
    result.update(
        {
            "p10": p10,
            "p90": p90,
            "spread_source": source,
        }
    )
    return result


def _validate_draw_summary_parity(simulation, products, rows):
    if not rows:
        return
    full_home = [row["full_home"] for row in rows]
    full_away = [row["full_away"] for row in rows]
    first_home = [row["first_home"] for row in rows]
    first_away = [row["first_away"] for row in rows]

    full_probabilities = _draw_probabilities(full_home, full_away)
    first_probabilities = _draw_probabilities(first_home, first_away)
    if "full_game_side" in products:
        winner = _strict_projection_probabilities(
            simulation.get("winner_summary"),
            "projection winner summary",
        )
        _require_draw_parity(
            winner,
            full_probabilities,
            "draw rows contradict projection winner summary",
        )
    for label, segment, expected in (
        ("full_game", simulation.get("full_game"), full_probabilities),
        ("first_five", simulation.get("first_five"), first_probabilities),
    ):
        if not isinstance(segment, Mapping):
            raise MarketThresholdError(
                f"projection {label} summary must be a mapping"
            )
        actual = {
            side: _strict_contract_probability(
                segment.get(
                    "tie_probability"
                    if side == "tie"
                    else f"{side}_win_probability"
                ),
                f"projection {label} {side} probability",
            )
            for side in ("home", "away", "tie")
        }
        _require_draw_parity(
            actual,
            expected,
            f"draw rows contradict projection {label} probabilities",
        )

    score_summary = simulation.get("score_summary")
    if "full_game_total" in products:
        actual = _strict_projection_mean_stddev(
            score_summary.get("full_game_total"),
            "projection full_game_total summary",
        )
        home_stats = _draw_score_stats(full_home)
        away_stats = _draw_score_stats(full_away)
        total_stats = _draw_score_stats(
            [home + away for home, away in zip(full_home, full_away)]
        )
        total_stats["mean"] = home_stats["mean"] + away_stats["mean"]
        _require_draw_parity(
            actual,
            total_stats,
            "draw rows contradict projection full_game_total summary",
        )
    if "first_five_total" in products:
        actual = _strict_projection_mean_stddev(
            score_summary.get("first_five_total"),
            "projection first_five_total summary",
        )
        _require_draw_parity(
            actual,
            _draw_score_stats(
                [home + away for home, away in zip(first_home, first_away)]
            ),
            "draw rows contradict projection first_five_total summary",
        )
    if "full_game_handicap" in products:
        actual = _strict_projection_margin_summary(
            simulation.get("margin_summary")
        )
        margins = [home - away for home, away in zip(full_home, full_away)]
        expected = {"mean": _round(sum(margins) / len(margins))}
        if actual["spread_source"] == "percentiles":
            expected.update(
                {
                    "p10": _draw_percentile(margins, 10),
                    "p90": _draw_percentile(margins, 90),
                }
            )
        else:
            expected["stddev"] = _draw_score_stats(margins)["stddev"]
        _require_draw_parity(
            actual,
            expected,
            "draw rows contradict projection margin summary",
        )
    if "first_five_handicap" in products:
        first = simulation["first_five"]
        for side, values in (("home", first_home), ("away", first_away)):
            actual = _strict_projection_mean_stddev(
                first.get(side),
                f"projection first_five {side} summary",
            )
            _require_draw_parity(
                actual,
                _draw_score_stats(values),
                f"draw rows contradict projection first_five {side} summary",
            )


def _draw_probabilities(home, away):
    count = len(home)
    return {
        "home": _round(
            sum(left > right for left, right in zip(home, away)) / count
        ),
        "away": _round(
            sum(left < right for left, right in zip(home, away)) / count
        ),
        "tie": _round(
            sum(left == right for left, right in zip(home, away)) / count
        ),
    }


def _draw_score_stats(values):
    mean = sum(values) / len(values)
    variance = sum((value - mean) ** 2 for value in values) / len(values)
    return {"mean": _round(mean), "stddev": _round(math.sqrt(variance))}


def _draw_percentile(values, percentile):
    ordered = sorted(values)
    position = (len(ordered) - 1) * percentile / 100.0
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return float(ordered[lower])
    fraction = position - lower
    return _round(
        ordered[lower] + fraction * (ordered[upper] - ordered[lower])
    )


def _require_draw_parity(actual, expected, message):
    for field, value in expected.items():
        if field in actual and actual[field] != value:
            raise MarketThresholdError(message)


def _validated_newcomer_projection(simulation, products):
    result = dict(simulation)
    segments = {}
    for name in ("full_game", "first_five"):
        segment = simulation.get(name)
        if not isinstance(segment, Mapping):
            raise MarketThresholdError(
                f"newcomer guardrail requires {name} projection"
            )
        home_team = segment.get("home_team")
        away_team = segment.get("away_team")
        if (
            not _is_canonical_stable_id(home_team)
            or not _is_canonical_stable_id(away_team)
            or home_team == away_team
        ):
            raise MarketThresholdError(
                f"newcomer guardrail {name} participants are invalid"
            )
        probabilities = {
            side: _strict_contract_probability(
                segment.get(f"{side}_win_probability"),
                f"newcomer guardrail {name} {side} probability",
            )
            for side in ("home", "away")
        }
        if sum(probabilities.values()) > 1.0 + _PUBLIC_PROBABILITY_TOLERANCE:
            raise MarketThresholdError(
                f"newcomer guardrail {name} probabilities are invalid"
            )
        segments[name] = dict(segment)
    full_participants = (
        segments["full_game"]["home_team"],
        segments["full_game"]["away_team"],
    )
    first_participants = (
        segments["first_five"]["home_team"],
        segments["first_five"]["away_team"],
    )
    if first_participants != full_participants:
        raise MarketThresholdError(
            "first-five ordered participants contradict full-game projection"
        )
    side = products.get("full_game_side")
    full = segments["full_game"]
    if side is not None and (
        side["home_team"] != full["home_team"]
        or side["away_team"] != full["away_team"]
    ):
        raise MarketThresholdError(
            "full-game side product contradicts projection participants"
        )
    for name in ("full_game_handicap", "first_five_handicap"):
        product = products.get(name)
        if product is None:
            continue
        segment = segments[product["segment"]]
        participants = {segment["home_team"], segment["away_team"]}
        displayed = product["displayed_selection"]
        if (
            product["team_id"] not in participants
            or displayed["team_id"] not in participants
        ):
            raise MarketThresholdError(
                f"{name} product contradicts projection participants"
            )
        _displayed_handicap_selection(product, segment)
    result.update(segments)
    return result


def _priority_guardrail_context(context):
    if "priority_guardrails" not in context:
        return None
    raw = context["priority_guardrails"]
    fields = set(raw) if isinstance(raw, Mapping) else None
    if fields not in (
        _LEGACY_PRIORITY_GUARDRAIL_FIELDS,
        _CURRENT_PRIORITY_GUARDRAIL_FIELDS,
    ):
        raise MarketThresholdError(
            "priority guardrail policy fields do not match the approved contract"
        )
    bullpen = _strict_probability(raw["minimum_bullpen_confidence"])
    edge = _strict_probability(raw["weak_under_edge_ceiling"])
    outs = _strict_nonnegative_integer(raw["newcomer_max_outs"])
    pitches = _strict_nonnegative_integer(
        raw["newcomer_max_pitch_mix_opportunities"]
    )
    if (
        bullpen is None
        or not 0.0 <= bullpen <= 1.0
        or edge is None
        or not 0.0 < edge <= 0.25
    ):
        raise MarketThresholdError("priority guardrail probability values are invalid")
    result = {
        "minimum_bullpen_confidence": bullpen,
        "weak_under_edge_ceiling": edge,
        "newcomer_max_outs": outs,
        "newcomer_max_pitch_mix_opportunities": pitches,
    }
    if fields == _LEGACY_PRIORITY_GUARDRAIL_FIELDS:
        return result

    starter_edge = _strict_probability(raw["starter_survival_minimum_edge"])
    starter_uncertainty = _strict_nonnegative_number(
        raw["starter_uncertainty_threshold"],
        "priority guardrail starter uncertainty threshold",
    )
    bullpen_tail_advantage = _strict_probability(
        raw["full_game_bullpen_tail_advantage"]
    )
    bullpen_tail_risk = _strict_probability(
        raw["late_bullpen_tail_risk_threshold"]
    )
    if (
        starter_edge is None
        or not 0.0 <= starter_edge <= 1.0
        or starter_uncertainty > 4.0
        or bullpen_tail_advantage is None
        or not 0.0 <= bullpen_tail_advantage <= 1.0
        or bullpen_tail_risk is None
        or not 0.0 <= bullpen_tail_risk <= 1.0
    ):
        raise MarketThresholdError("priority guardrail probability values are invalid")
    result.update(
        {
            "starter_survival_minimum_edge": starter_edge,
            "starter_uncertainty_threshold": starter_uncertainty,
            "full_game_bullpen_tail_advantage": bullpen_tail_advantage,
            "late_bullpen_tail_risk_threshold": bullpen_tail_risk,
        }
    )
    return result


def _bullpen_confidence_context(context):
    if "bullpen_confidence" not in context:
        return None
    raw = context["bullpen_confidence"]
    if not isinstance(raw, Mapping) or set(raw) != {"home", "away"}:
        raise MarketThresholdError(
            "bullpen confidence must contain exact home and away entries"
        )
    result = {side: _strict_probability(raw[side]) for side in ("home", "away")}
    if any(value is None or not 0.0 <= value <= 1.0 for value in result.values()):
        raise MarketThresholdError("bullpen confidence must be between zero and one")
    return result


def _starter_survival_context(context):
    if "starter_survival" not in context:
        return None
    raw = context["starter_survival"]
    if not isinstance(raw, Mapping) or set(raw) != {"home", "away"}:
        raise MarketThresholdError(
            "starter survival must contain exact home and away entries"
        )
    result = {}
    for side in ("home", "away"):
        row = raw[side]
        if not isinstance(row, Mapping) or set(row) != {
            "expected_outs",
            "exit_before_5",
            "uncertainty",
        }:
            raise MarketThresholdError(
                "starter survival fields do not match the approved contract"
            )
        expected_outs = _strict_nonnegative_number(
            row["expected_outs"], "starter survival expected outs"
        )
        if expected_outs > 27.0:
            raise MarketThresholdError(
                "starter survival expected outs must be between zero and 27"
            )
        result[side] = {
            "expected_outs": expected_outs,
            "exit_before_5": _strict_contract_probability(
                row["exit_before_5"], "starter survival exit-before-five"
            ),
            "uncertainty": _strict_nonnegative_number(
                row["uncertainty"], "starter survival uncertainty"
            ),
        }
    return result


def _bullpen_tail_risk_context(context):
    if "bullpen_tail_risk" not in context:
        return None
    raw = context["bullpen_tail_risk"]
    if not isinstance(raw, Mapping) or set(raw) != {"home", "away"}:
        raise MarketThresholdError(
            "bullpen tail risk must contain exact home and away entries"
        )
    result = {}
    for side in ("home", "away"):
        row = raw[side]
        if not isinstance(row, Mapping) or set(row) != {
            "risk",
            "variance_weight",
            "effective_sigma",
        }:
            raise MarketThresholdError(
                "bullpen tail risk fields do not match the approved contract"
            )
        risk = _strict_contract_probability(
            row["risk"], "bullpen tail risk risk"
        )
        variance_weight = _strict_contract_probability(
            row["variance_weight"], "bullpen tail risk variance_weight"
        )
        effective_sigma = _strict_contract_probability(
            row["effective_sigma"], "bullpen tail risk effective_sigma"
        )
        if not math.isclose(
            effective_sigma,
            variance_weight * risk,
            rel_tol=1e-12,
            abs_tol=1e-12,
        ):
            raise MarketThresholdError(
                "bullpen tail risk effective sigma contradicts risk and variance weight"
            )
        result[side] = {
            "risk": risk,
            "variance_weight": variance_weight,
            "effective_sigma": effective_sigma,
        }
    return result


def _starter_sample_context(context):
    if "starter_sample" not in context:
        return None
    raw = context["starter_sample"]
    if not isinstance(raw, Mapping) or set(raw) != {"home", "away"}:
        raise MarketThresholdError(
            "starter sample must contain exact home and away entries"
        )
    result = {}
    for side in ("home", "away"):
        row = raw[side]
        legacy_fields = {
            "outs",
            "pitch_mix_opportunities",
        }
        current_fields = {
            *legacy_fields,
            "exit_opportunities",
            "exit_history_available",
        }
        fields = frozenset(row) if isinstance(row, Mapping) else frozenset()
        if not isinstance(row, Mapping) or fields not in {
            frozenset(legacy_fields),
            frozenset(current_fields),
        }:
            raise MarketThresholdError(
                "starter sample fields do not match the approved contract"
            )
        outs = _strict_nonnegative_number(row["outs"], "starter sample outs")
        pitches = _strict_nonnegative_integer(row["pitch_mix_opportunities"])
        exit_opportunities = 0
        exit_history_available = False
        if fields == current_fields:
            exit_opportunities = _strict_nonnegative_integer(
                row["exit_opportunities"]
            )
            exit_history_available = row["exit_history_available"]
            if type(exit_history_available) is not bool:
                raise MarketThresholdError(
                    "starter sample exit history availability must be boolean"
                )
            if exit_history_available != (exit_opportunities > 0):
                raise MarketThresholdError(
                    "starter sample exit history availability contradicts opportunities"
                )
        result[side] = {
            "outs": outs,
            "pitch_mix_opportunities": pitches,
            "exit_opportunities": exit_opportunities,
            "exit_history_available": exit_history_available,
        }
    return result


def _weak_under_bullpen_conflict(
    products,
    policy,
    confidence=None,
    bullpen_tail_risk=None,
):
    total = products.get("full_game_total")
    if total is None:
        return None
    probabilities = _decision_probabilities(
        total, _TOTAL_PROBABILITY_FIELDS
    )
    under = probabilities["under"]
    if _probability_order_is_ambiguous(total, "under", "over"):
        return None
    if under <= probabilities["over"]:
        return None
    upper_boundary = 0.5 + policy["weak_under_edge_ceiling"]
    if _public_probability_near_boundary(total, "under", upper_boundary):
        return None
    if under > upper_boundary:
        return None
    low_confidence = confidence is not None and (
        min(confidence.values()) < policy["minimum_bullpen_confidence"]
    )
    high_tail_risk = bullpen_tail_risk is not None and (
        max(row["risk"] for row in bullpen_tail_risk.values())
        >= policy["late_bullpen_tail_risk_threshold"]
    )
    if not low_confidence and not high_tail_risk:
        return None
    return {
        "kind": "total",
        "segment": "full_game",
        "direction": "under",
        "line": float(total["line"]),
        "reason": (
            "weak_under_low_bullpen_confidence"
            if low_confidence
            else "weak_under_late_bullpen_tail_risk"
        ),
    }


def _starter_survival_blocks(
    products,
    simulation,
    policy,
    starter_survival,
    bullpen_tail_risk,
):
    blocks = []
    full = _mapping(simulation.get("full_game"))
    first = _mapping(simulation.get("first_five"))

    side = products.get("full_game_side")
    side_probabilities = side["probabilities"] if side is not None else full
    selected_full_side = (
        _selected_product_side(side)
        if side is not None
        else _selected_probability_side(side_probabilities)
    )
    if (
        full
        and selected_full_side is not None
        and bullpen_tail_risk is not None
        and _fragile_starter_selection(
            selected_full_side, starter_survival, policy
        )
        and _lacks_bullpen_tail_advantage(
            selected_full_side, bullpen_tail_risk, policy
        )
    ):
        blocks.append(
            _starter_survival_block(
                "side",
                "full_game",
                team_id=_segment_team_id(full, selected_full_side),
            )
        )

    handicap = products.get("full_game_handicap")
    if handicap is not None and bullpen_tail_risk is not None:
        selected_handicap = _displayed_handicap_selection(handicap, full)
        handicap_side = selected_handicap["side"]
        if _fragile_starter_selection(
            handicap_side, starter_survival, policy
        ) and _lacks_bullpen_tail_advantage(
            handicap_side, bullpen_tail_risk, policy
        ):
            blocks.append(
                _starter_survival_block(
                    "handicap",
                    "full_game",
                    team_id=selected_handicap["team_id"],
                    line=selected_handicap["line"],
                )
            )

    if first:
        selected_first_side = _selected_probability_side(first)
        if _fragile_starter_selection(
            selected_first_side, starter_survival, policy
        ):
            blocks.append(
                _starter_survival_block(
                    "side",
                    "first_five",
                    team_id=_segment_team_id(first, selected_first_side),
                )
            )
    return blocks


def _fragile_starter_selection(selected, starter_survival, policy):
    opponent = "away" if selected == "home" else "home"
    selected_survival = 1.0 - starter_survival[selected]["exit_before_5"]
    opponent_survival = 1.0 - starter_survival[opponent]["exit_before_5"]
    survival_edge = selected_survival - opponent_survival
    max_uncertainty = max(
        row["uncertainty"] for row in starter_survival.values()
    )
    return (
        survival_edge <= policy["starter_survival_minimum_edge"]
        and max_uncertainty >= policy["starter_uncertainty_threshold"]
    )


def _lacks_bullpen_tail_advantage(selected, bullpen_tail_risk, policy):
    opponent = "away" if selected == "home" else "home"
    tail_advantage = (
        bullpen_tail_risk[opponent]["risk"]
        - bullpen_tail_risk[selected]["risk"]
    )
    return tail_advantage <= policy["full_game_bullpen_tail_advantage"]


def _starter_survival_block(kind, segment, *, team_id, line=None):
    block = {
        "kind": kind,
        "segment": segment,
        "team_id": str(team_id),
        "reason": "starter_survival_uncertainty_gate",
    }
    if line is not None:
        block["line"] = float(line)
    return block


def _newcomer_sample_blocks(products, simulation, policy, samples):
    small = {
        side
        for side, row in samples.items()
        if row["outs"] <= policy["newcomer_max_outs"]
        and row["pitch_mix_opportunities"]
        <= policy["newcomer_max_pitch_mix_opportunities"]
    }
    if not small:
        return []
    blocks = []
    full = _mapping(simulation.get("full_game"))
    side = products.get("full_game_side")
    side_probabilities = side["probabilities"] if side is not None else full
    selected_full_side = (
        _selected_product_side(side)
        if side is not None
        else _selected_probability_side(side_probabilities)
    )
    if full and selected_full_side is not None and selected_full_side in small:
        blocks.append(
            _newcomer_block(
                "side",
                "full_game",
                team_id=_segment_team_id(full, selected_full_side),
            )
        )
    handicap = products.get("full_game_handicap")
    if handicap is not None:
        selected_handicap = _displayed_handicap_selection(handicap, full)
        handicap_side = selected_handicap["side"]
        if handicap_side in small:
            blocks.append(
                _newcomer_block(
                    "handicap",
                    "full_game",
                    team_id=selected_handicap["team_id"],
                    line=selected_handicap["line"],
                )
            )
    first = _mapping(simulation.get("first_five"))
    selected_first_side = _selected_probability_side(first)
    if first and selected_first_side in small:
        blocks.append(
            _newcomer_block(
                "side",
                "first_five",
                team_id=_segment_team_id(first, selected_first_side),
            )
        )
    for product_name, segment in (
        ("full_game_total", "full_game"),
        ("first_five_total", "first_five"),
    ):
        total = products.get(product_name)
        if total is None:
            continue
        probabilities = _decision_probabilities(
            total, _TOTAL_PROBABILITY_FIELDS
        )
        if (
            not _probability_order_is_ambiguous(total, "under", "over")
            and probabilities["under"] > probabilities["over"]
        ):
            blocks.append(
                _newcomer_block(
                    "total",
                    segment,
                    direction="under",
                    line=total["line"],
                )
            )
    return blocks


def _selected_probability_side(probabilities):
    home = probabilities.get("home_win_probability")
    away = probabilities.get("away_win_probability")
    if home is None or away is None:
        home = probabilities.get("home", 0.0)
        away = probabilities.get("away", 0.0)
    return (
        "home"
        if float(home) >= float(away)
        else "away"
    )


def _segment_team_id(segment, side):
    return str(segment.get(f"{side}_team", side.upper()))


def _displayed_handicap_selection(product, segment):
    if "displayed_selection" not in product:
        return _computed_handicap_selection(product, segment)
    raw = product["displayed_selection"]
    if not isinstance(raw, Mapping) or set(raw) != _DISPLAYED_HANDICAP_FIELDS:
        raise MarketThresholdError(
            "displayed handicap selection fields do not match the approved contract"
        )
    team_id = raw["team_id"]
    if type(team_id) is not str or not team_id.strip():
        raise MarketThresholdError(
            "displayed handicap selection team_id must be non-empty text"
        )
    line = _strict_finite_number(
        raw["line"], "displayed handicap selection line"
    )
    selection_probability = _strict_contract_probability(
        raw["selection_probability"],
        "displayed handicap selection probability",
    )
    if selection_probability < 0.5:
        raise MarketThresholdError(
            "displayed handicap selection probability must be at least one half"
        )
    home_team = segment["home_team"]
    away_team = segment["away_team"]
    stated_team = product["team_id"]
    if stated_team not in {home_team, away_team}:
        raise MarketThresholdError(
            "displayed handicap selection contradicts projection participants"
        )
    stated_line = float(product["line"])
    expected_team = (
        stated_team
        if line == stated_line
        else away_team if stated_team == home_team else home_team
    )
    if line not in {stated_line, -stated_line} or team_id.strip() != expected_team:
        raise MarketThresholdError(
            "displayed handicap selection contradicts projection participants"
        )
    if _DECISION_PROBABILITIES_KEY in product:
        expected = _computed_handicap_selection(product, segment)
        if (
            team_id.strip() != expected["team_id"]
            or line != expected["line"]
            or not _within_decision_tolerance(
                selection_probability, expected["selection_probability"]
            )
        ):
            raise MarketThresholdError(
                "displayed handicap selection contradicts decision probabilities"
            )
        return expected
    return {
        "side": "home" if expected_team == home_team else "away",
        "team_id": expected_team,
        "line": line,
        "selection_probability": selection_probability,
    }


def _selected_product_side(product):
    probabilities = _decision_probabilities(product, {"home", "away", "tie"})
    return "home" if probabilities["home"] >= probabilities["away"] else "away"


def _probability_order_is_ambiguous(product, left, right):
    if _DECISION_PROBABILITIES_KEY in product:
        return False
    probabilities = product["probabilities"]
    return abs(
        _public_probability_tick(probabilities[left])
        - _public_probability_tick(probabilities[right])
    ) <= 1


def _public_probability_near_boundary(product, field, boundary):
    if _DECISION_PROBABILITIES_KEY in product:
        return False
    value = Decimal(str(product["probabilities"][field]))
    limit = Decimal(str(boundary))
    return abs(value - limit) <= _PUBLIC_PROBABILITY_QUANTUM / 2


def _public_probability_tick(value):
    scaled = Decimal(str(value)) / _PUBLIC_PROBABILITY_QUANTUM
    return int(scaled.to_integral_value(rounding=ROUND_HALF_EVEN))


def _computed_handicap_selection(product, segment):
    home_team = segment["home_team"]
    away_team = segment["away_team"]
    stated_team = product["team_id"]
    stated_line = float(product["line"])
    probabilities = _decision_probabilities(
        product, _HANDICAP_PROBABILITY_FIELDS
    )
    cover = probabilities["cover"]
    no_cover = probabilities["no_cover"]
    if cover >= no_cover:
        selected_team = stated_team
        selected_line = stated_line
    else:
        selected_team = away_team if stated_team == home_team else home_team
        selected_line = -stated_line
    return {
        "side": "home" if selected_team == home_team else "away",
        "team_id": selected_team,
        "line": selected_line,
        "selection_probability": max(cover, no_cover),
    }


def _newcomer_block(kind, segment, *, direction=None, team_id=None, line=None):
    block = {
        "kind": kind,
        "segment": segment,
        "reason": "newcomer_starter_sample_gate",
    }
    if direction is not None:
        block["direction"] = direction
    if team_id is not None:
        block["team_id"] = str(team_id)
    if line is not None:
        block["line"] = float(line)
    return block


def _strict_nonnegative_number(value, label):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise MarketThresholdError(f"{label} must be numeric")
    try:
        result = float(value)
    except OverflowError:
        raise MarketThresholdError(
            f"{label} must be finite and nonnegative"
        ) from None
    if not math.isfinite(result) or result < 0.0:
        raise MarketThresholdError(f"{label} must be finite and nonnegative")
    return result


def _strict_finite_number(value, label):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise MarketThresholdError(f"{label} must be numeric")
    try:
        result = float(value)
    except OverflowError:
        raise MarketThresholdError(f"{label} must be finite") from None
    if not math.isfinite(result):
        raise MarketThresholdError(f"{label} must be finite")
    return result


def _strict_contract_probability(value, label):
    result = _strict_nonnegative_number(value, label)
    if result > 1.0:
        raise MarketThresholdError(f"{label} must be between zero and one")
    return result


def _strict_nonnegative_integer(value):
    if type(value) is not int or value < 0:
        raise MarketThresholdError(
            "priority guardrail sample thresholds must be nonnegative integers"
        )
    return value


def _conversion_gate_context(context):
    if "run_conversion_gate" not in context:
        return None
    try:
        return normalize_run_conversion_gate(context["run_conversion_gate"])
    except RunConversionSupportError as error:
        raise MarketThresholdError(str(error)) from error


def _starter_collapse_context(context):
    if "starter_collapse" not in context:
        return None
    raw = context["starter_collapse"]
    if not isinstance(raw, Mapping) or set(raw) != {"home", "away"}:
        raise MarketThresholdError(
            "starter collapse context must contain exact home and away entries"
        )
    result = {
        side: _strict_probability(raw[side])
        for side in ("home", "away")
    }
    if any(value is None or not 0.0 <= value <= 1.0 for value in result.values()):
        raise MarketThresholdError(
            "starter collapse probabilities must be between zero and one"
        )
    return result


def _conversion_gate_blocks(products, full, first, support):
    if support["schema_version"] == "run-conversion-gate.v1":
        return _legacy_conversion_gate_blocks(products, full, first, support)

    blocks = []
    reason = (
        RUN_CONVERSION_UNAVAILABLE_REASON
        if support["status"] == "artifact_unavailable"
        else "run_conversion_gate_failed"
    )

    def blocked(side):
        row = support[side]
        return row["response_active"] and not row["supported"]

    side = products.get("full_game_side")
    if side is not None:
        direction = _selected_product_side(side)
        if direction is not None and blocked(direction):
            blocks.append(_guardrail_block("side", "full_game", reason=reason))

    for product_name, segment, simulation in (
        ("full_game_handicap", "full_game", full),
        ("first_five_handicap", "first_five", first),
    ):
        handicap = products.get(product_name)
        if handicap is None:
            continue
        selected_handicap = _displayed_handicap_selection(handicap, simulation)
        if blocked(selected_handicap["side"]):
            blocks.append(
                _guardrail_block(
                    "handicap",
                    segment,
                    team_id=selected_handicap["team_id"],
                    line=selected_handicap["line"],
                    reason=reason,
                )
            )

    active = [support[side] for side in ("home", "away") if support[side]["response_active"]]
    for product_name, segment in (
        ("full_game_total", "full_game"),
        ("first_five_total", "first_five"),
    ):
        total = products.get(product_name)
        if total is None:
            continue
        probabilities = _decision_probabilities(total, _TOTAL_PROBABILITY_FIELDS)
        selected_over = (
            not _probability_order_is_ambiguous(total, "over", "under")
            and probabilities["over"] > probabilities["under"]
        )
        if selected_over and active and all(not row["supported"] for row in active):
            blocks.append(_guardrail_block("total", segment, reason=reason))
    return blocks


def _legacy_conversion_gate_blocks(products, full, first, support):
    blocks = []
    side = products.get("full_game_side")
    if side is not None:
        direction = _selected_product_side(side)
        if direction is not None and not support[direction]["supported"]:
            blocks.append(_guardrail_block("side", "full_game"))
    handicap = products.get("full_game_handicap")
    if handicap is not None:
        selected = _displayed_handicap_selection(handicap, full)
        if not support[selected["side"]]["supported"]:
            blocks.append(_guardrail_block(
                "handicap", "full_game", team_id=selected["team_id"], line=selected["line"]
            ))
    if first:
        direction = (
            "home"
            if float(first.get("home_win_probability", 0.0))
            >= float(first.get("away_win_probability", 0.0))
            else "away"
        )
        if not support[direction]["supported"]:
            blocks.append(_guardrail_block("side", "first_five"))
    if not any(support[side]["supported"] for side in ("home", "away")):
        for product_name, segment in (
            ("full_game_total", "full_game"),
            ("first_five_total", "first_five"),
        ):
            total = products.get(product_name)
            if total is None:
                continue
            probabilities = _decision_probabilities(total, _TOTAL_PROBABILITY_FIELDS)
            if (
                not _probability_order_is_ambiguous(total, "over", "under")
                and probabilities["over"] > probabilities["under"]
            ):
                blocks.append(_guardrail_block("total", segment))
    return blocks


def _guardrail_block(kind, segment, *, team_id=None, line=None, reason="run_conversion_gate_failed"):
    block = {
        "kind": kind,
        "segment": segment,
        "reason": reason,
    }
    if team_id is not None:
        block["team_id"] = team_id
    if line is not None:
        block["line"] = line
    return block


def _first_five_under_conflict(products, simulation, collapse):
    total = products.get("first_five_total")
    if total is None:
        return None
    probabilities = _decision_probabilities(total, _TOTAL_PROBABILITY_FIELDS)
    if (
        _probability_order_is_ambiguous(total, "under", "over")
        or probabilities["under"] <= probabilities["over"]
    ):
        return None
    first = _mapping(simulation.get("first_five"))
    direction = (
        "home"
        if float(first.get("home_win_probability", 0.0))
        >= float(first.get("away_win_probability", 0.0))
        else "away"
    )
    opponent = "away" if direction == "home" else "home"
    score = _mapping(first.get(direction))
    p75 = _strict_finite_number(
        score.get("p75", 0.0),
        "first-five selected score p75",
    )
    if collapse[opponent] < collapse[direction] or p75 < 4.0:
        return None
    return {
        "kind": "total",
        "segment": "first_five",
        "reason": "first_five_side_under_collapse_conflict",
    }


def _side_priority_blocks(side, direction, team_id, policy, context):
    if policy is None:
        return [{
            "kind": "side",
            "team_id": team_id,
            "reason": "side_priority_policy_missing",
        }]
    if not isinstance(policy, Mapping):
        raise MarketThresholdError("side priority policy must be a mapping")
    allowed = {
        "calibration_status",
        "minimum_no_tie_probability",
        "minimum_win_probability_gap",
        "require_v1_v2_direction_agreement",
    }
    if set(policy) != allowed:
        raise MarketThresholdError("side priority policy fields do not match the approved contract")
    status = policy.get("calibration_status")
    no_tie_minimum = _strict_probability(policy.get("minimum_no_tie_probability"))
    gap_minimum = _strict_probability(policy.get("minimum_win_probability_gap"))
    agreement_required = policy.get("require_v1_v2_direction_agreement")
    if not isinstance(agreement_required, bool):
        raise MarketThresholdError("side priority direction-agreement setting must be boolean")
    if status == "pending":
        if no_tie_minimum is not None or gap_minimum is not None:
            raise MarketThresholdError("pending side priority policy cannot declare thresholds")
        return [{
            "kind": "side",
            "team_id": team_id,
            "reason": "side_priority_calibration_pending",
        }]
    if status != "calibrated":
        raise MarketThresholdError("side priority calibration status is unsupported")
    if no_tie_minimum is None or not 0.5 < no_tie_minimum < 1.0:
        raise MarketThresholdError("calibrated no-tie probability must be between 0.5 and 1")
    if gap_minimum is None or not 0.0 < gap_minimum < 1.0:
        raise MarketThresholdError("calibrated win-probability gap must be between 0 and 1")

    blocks = []
    conditional = side["conditional_probabilities"][direction]
    probabilities = side["probabilities"]
    gap = abs(probabilities["home"] - probabilities["away"])
    if conditional < no_tie_minimum:
        blocks.append({
            "kind": "side",
            "team_id": team_id,
            "reason": "side_no_tie_probability_below_calibrated_minimum",
        })
    if gap < gap_minimum:
        blocks.append({
            "kind": "side",
            "team_id": team_id,
            "reason": "side_win_probability_gap_below_calibrated_minimum",
        })
    if agreement_required:
        agreement = context.get("v1_v2_direction_agreement") if isinstance(context, Mapping) else None
        if agreement is None:
            reason = "v1_v2_direction_agreement_missing"
        elif agreement is not True:
            reason = "v1_v2_direction_disagreement"
        else:
            reason = None
        if reason:
            blocks.append({"kind": "side", "team_id": team_id, "reason": reason})
    return blocks


def _strict_probability(value):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise MarketThresholdError("side priority thresholds must be numeric")
    try:
        result = float(value)
    except OverflowError:
        raise MarketThresholdError(
            "side priority thresholds must be finite"
        ) from None
    if not math.isfinite(result):
        raise MarketThresholdError("side priority thresholds must be finite")
    return result


def _handicap_from_market(asian, game):
    if not asian:
        return None
    rows = {str(key): value for key, value in asian.items() if str(key) in {"-1.5", "+1.5"}}
    if not rows:
        return None
    home = str(game.get("home", "HOME"))
    away = str(game.get("away", "AWAY"))
    selected = rows.get("-1.5") or rows.get("+1.5")
    line = float(selected.get("line", -1.5)) if isinstance(selected, Mapping) else float(selected)
    team_id = home if line < 0 else away
    return {"team_id": team_id, "line": line}


def _source_provenance(source, snapshot):
    return {
        "source": source.get("source"),
        "url": source.get("url") or _mapping(snapshot.get("metadata")).get("oddsportal_page"),
        "fetched_at": _mapping(snapshot.get("metadata")).get("fetched_at"),
    }


def _market_prices(betman, oddsportal):
    return {
        "betman": {
            key: value
            for key, value in betman.items()
            if key in {"full_game_total", "first5_total"}
        },
        "oddsportal": {
            key: value for key, value in oddsportal.items() if key in {"moneyline", "asian_handicap_1_5"}
        },
    }


def _normalize_handicap(value, values):
    if value is None:
        return None
    if isinstance(value, Mapping):
        return {"team_id": value.get("team_id") or value.get("team"), "line": value.get("line", value.get("handicap"))}
    team_id = values.get("full_game_handicap_team_id")
    if team_id is None:
        raise MarketThresholdError("handicap threshold requires team_id")
    return {"team_id": team_id, "line": value}


def _has_threshold_values(snapshot):
    return any(
        value is not None
        for value in (
            snapshot.full_game_total,
            snapshot.first_five_total,
            snapshot.full_game_handicap,
            snapshot.first_five_handicap,
            snapshot.moneyline,
        )
    )


def _unavailable_products(snapshot, products=None):
    products = products or {}
    missing = {}
    if "full_game_side" not in products:
        missing["full_game_side"] = "moneyline_threshold_missing"
    if "full_game_handicap" not in products:
        missing["full_game_handicap"] = "full_game_handicap_threshold_missing"
    if "first_five_handicap" not in products:
        missing["first_five_handicap"] = "first_five_handicap_threshold_missing"
    if "full_game_total" not in products:
        missing["full_game_total"] = "full_game_total_threshold_missing"
    if "first_five_total" not in products:
        missing["first_five_total"] = "first_five_total_threshold_missing"
    return missing


def _draw_rows(simulation):
    validated = simulation.get(_VALIDATED_DRAW_ROWS_KEY)
    if isinstance(validated, tuple):
        return validated
    raw = simulation.get("draws") or simulation.get("draw_records") or simulation.get("simulated_draws")
    if not isinstance(raw, (list, tuple)):
        return []
    rows = []
    for value in raw:
        if isinstance(value, Mapping):
            first = _mapping(value.get("first_five"))
            full = _mapping(value.get("full_game"))
            row = {
                "first_home": _number_or_none(value.get("first_home", first.get("home"))),
                "first_away": _number_or_none(value.get("first_away", first.get("away"))),
                "full_home": _number_or_none(value.get("full_home", full.get("home"))),
                "full_away": _number_or_none(value.get("full_away", full.get("away"))),
            }
        elif isinstance(value, (list, tuple)) and len(value) >= 4:
            row = {key: _number_or_none(item) for key, item in zip(("first_home", "first_away", "full_home", "full_away"), value[:4])}
        else:
            continue
        if all(item is not None for item in row.values()):
            rows.append({key: int(item) for key, item in row.items()})
    return rows


def _stddev_from_percentiles(summary):
    percentiles = _mapping(summary.get("percentiles"))
    p10 = _number_or_none(summary.get("p10", percentiles.get("p10")))
    p90 = _number_or_none(summary.get("p90", percentiles.get("p90")))
    if p10 is not None and p90 is not None:
        return max(0.001, (p90 - p10) / 2.563)
    return max(0.001, _float(summary.get("stddev")))


def _normal_tail(mean, stddev, threshold):
    return 1.0 - _normal_cdf(threshold, mean, stddev)


def _normal_cdf(value, mean, stddev):
    if stddev <= 0:
        return 1.0 if mean <= value else 0.0
    return 0.5 * (1.0 + math.erf((value - mean) / (stddev * math.sqrt(2.0))))


def _mapping(value):
    return value if isinstance(value, Mapping) else {}


def _text(value):
    return str(value).strip() if value is not None and str(value).strip() else ""


def _number_or_none(value):
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def _float(value):
    result = _number_or_none(value)
    return result if result is not None else 0.0


def _round(value):
    return round(float(value), 6)


def _jsonable(value):
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return value


def _canonical_bytes(value):
    return (json.dumps(_jsonable(value), ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


__all__ = [
    "MarketThresholdError",
    "ProjectionResult",
    "ThresholdSnapshot",
    "build_threshold_snapshot",
    "canonical_json_hash",
    "evaluate_market",
    "load_threshold_snapshot",
    "normalize_thresholds",
    "project",
    "recompute_legacy_integrated_priority_blocks",
    "run_projection",
    "translate_thresholds",
    "unavailable_market",
    "validated_integrated_market_evaluation",
    "validated_legacy_integrated_priority_blocks",
    "write_threshold_snapshot",
]
