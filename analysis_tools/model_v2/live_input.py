"""Validated compilation of live V2 baseball projection inputs."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
import math
from typing import Any

from .features import build_recency_features
from .offense import _DEFAULT_LEAGUE, _RATE_FIELDS, project_lineup


_LINEUP_SIZE = 9
_EWMA_HALF_LIFE_DAYS = 14.0


class LiveInputError(ValueError):
    """Raised when live projection inputs cannot be compiled safely."""


@dataclass(frozen=True)
class CompiledComponent:
    simulation: dict[str, Any]
    detail: dict[str, Any]
    quality_flags: tuple[str, ...]
    confidence: float

    def __post_init__(self):
        confidence = _rate(self.confidence, "confidence")
        object.__setattr__(self, "simulation", deepcopy(self.simulation))
        object.__setattr__(self, "detail", deepcopy(self.detail))
        object.__setattr__(self, "quality_flags", tuple(self.quality_flags))
        object.__setattr__(self, "confidence", confidence)


def compile_offense(
    lineup: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    hitter_profiles: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    visual_players: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    batting_cycle: Mapping[str, Any] | None,
    priors: Any,
    live_config: Any,
) -> CompiledComponent:
    """Compile a final batting order into simulation and reporting inputs."""

    try:
        normalized = tuple(
            _materialize_live_value(value)
            for value in (
                lineup,
                hitter_profiles,
                visual_players,
                batting_cycle,
                priors,
                live_config,
            )
        )
    except Exception as error:
        raise LiveInputError("could not materialize live offense input") from error
    return _compile_offense(*normalized)


def _materialize_live_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            key: _materialize_live_value(value[key])
            for key in value
        }
    if isinstance(value, Sequence) and not isinstance(
        value, (str, bytes, bytearray)
    ):
        return [_materialize_live_value(item) for item in value]
    return value


def _compile_offense(
    lineup: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    hitter_profiles: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    visual_players: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    batting_cycle: Mapping[str, Any] | None,
    priors: Any,
    live_config: Any,
) -> CompiledComponent:
    lineup_rows = _rows(lineup, "lineup", allow_empty=False)
    if len(lineup_rows) != _LINEUP_SIZE:
        raise LiveInputError("lineup must contain exactly nine players")
    ordered_lineup = sorted(lineup_rows, key=lambda row: _slot(row, "lineup"))
    slots = [_slot(row, "lineup") for row in ordered_lineup]
    if slots != list(range(1, _LINEUP_SIZE + 1)):
        raise LiveInputError("lineup must contain unique slots 1 through 9")
    player_ids = [_player_id(row, "lineup") for row in ordered_lineup]
    if len(set(player_ids)) != _LINEUP_SIZE:
        raise LiveInputError("lineup must contain nine unique players")

    profile_rows = _rows(hitter_profiles, "hitter_profiles", allow_empty=True)
    profiles_by_id = _index_players(profile_rows, "hitter_profiles")
    complete_profiles_by_id = {
        player_id: row
        for player_id, row in profiles_by_id.items()
        if _is_complete_hitter_profile(row)
    }
    secured_profiles = sum(
        player_id in complete_profiles_by_id for player_id in player_ids
    )
    minimum_profiles = _config_int(
        live_config,
        ("minimum_hitter_profiles",),
        "minimum_hitter_profiles",
        minimum=1,
        maximum=_LINEUP_SIZE,
    )
    if secured_profiles < minimum_profiles:
        raise LiveInputError(
            "hitter profile coverage "
            f"{secured_profiles}/{_LINEUP_SIZE} is below {minimum_profiles}"
        )

    visual_rows = _rows(visual_players, "visual_players", allow_empty=True)
    visual_by_id = _index_players(visual_rows, "visual_players")
    response_prior = _team_response_prior(priors)
    prior_strength = _response_prior_strength(priors)
    league = dict(_DEFAULT_LEAGUE)
    league["response"] = response_prior

    modeled_rows: list[dict[str, Any]] = []
    neutral_rows: list[dict[str, Any]] = []
    response_evidence: dict[str, dict[str, Any]] = {}
    visual_coverage = 0
    for lineup_row, player_id in zip(ordered_lineup, player_ids):
        slot = _slot(lineup_row, "lineup")
        profile = complete_profiles_by_id.get(player_id)
        row = deepcopy(profile) if profile is not None else {}
        row.update({"slot": slot, "player_id": player_id})

        evidence = _visual_evidence(visual_by_id.get(player_id), player_id)
        response_evidence[player_id] = evidence
        row["pitch_responses"] = _response_array(evidence, "pitch")
        row["velocity_responses"] = _response_array(evidence, "velocity")
        if evidence["secured"]:
            visual_coverage += 1
        modeled_rows.append(row)

        neutral = deepcopy(row)
        neutral["pitch_responses"] = []
        neutral["velocity_responses"] = []
        neutral_rows.append(neutral)

    projection = project_lineup(
        modeled_rows,
        league=league,
        prior_strength=prior_strength,
        phase="final",
    )
    neutral_projection = project_lineup(
        neutral_rows,
        league=league,
        prior_strength=prior_strength,
        phase="final",
    )
    cycle, cycle_flags = _compile_cycle(batting_cycle, live_config)
    full = projection["full_lineup"]
    cycle_traffic = cycle["traffic_adjustment"]
    cycle_damage = cycle["damage_adjustment"]

    confidence = _bounded(
        projection["confidence"] * secured_profiles / _LINEUP_SIZE
    )
    simulation = {
        "traffic_mean": _bounded(full["traffic_rate"] + cycle_traffic),
        "damage_mean": _bounded(full["damage_rate"] + cycle_damage),
        "first_five_runs": max(0.0, full["expected_runs"] * 5.0 / 9.0),
        "uncertainty": max(0.0, 1.0 - confidence),
    }
    if not all(math.isfinite(float(value)) for value in simulation.values()):
        raise LiveInputError("compiled offense simulation must be finite")

    quality_flags = list(cycle_flags)
    if secured_profiles < _LINEUP_SIZE:
        quality_flags.append(
            f"partial_hitter_profiles:{secured_profiles}/{_LINEUP_SIZE}"
        )
    if visual_coverage < _LINEUP_SIZE:
        quality_flags.append(
            f"partial_visual_players:{visual_coverage}/{_LINEUP_SIZE}"
        )

    response_summary = _response_summary(
        ordered_lineup=ordered_lineup,
        secured_profiles=set(complete_profiles_by_id).intersection(player_ids),
        evidence=response_evidence,
        projection=projection,
        response_prior=response_prior,
    )
    detail = {
        "baseline_traffic_mean": neutral_projection["full_lineup"]["traffic_rate"],
        "baseline_damage_mean": neutral_projection["full_lineup"]["damage_rate"],
        "response_owner": "offense",
        "starter_opponent_baseline": {
            "traffic_rate": simulation["traffic_mean"],
            "damage_rate": simulation["damage_mean"],
        },
        "coverage": {
            "hitter_profiles": secured_profiles,
            "visual_players": visual_coverage,
            "lineup_size": _LINEUP_SIZE,
        },
        "cycle": cycle,
        "response_summary": response_summary,
        "lineup_projection": projection,
    }
    return CompiledComponent(
        simulation=simulation,
        detail=detail,
        quality_flags=tuple(quality_flags),
        confidence=confidence,
    )


def _rows(value: Any, name: str, *, allow_empty: bool) -> list[Mapping[str, Any]]:
    raw = value.get("players") if isinstance(value, Mapping) else value
    if isinstance(value, Mapping) and "players" not in value and allow_empty:
        raw = []
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes, bytearray)):
        raise LiveInputError(f"{name} must contain a players sequence")
    rows = list(raw)
    if not rows and not allow_empty:
        raise LiveInputError(f"{name} cannot be empty")
    if any(not isinstance(row, Mapping) for row in rows):
        raise LiveInputError(f"{name} rows must be mappings")
    return rows


def _index_players(
    rows: Sequence[Mapping[str, Any]], name: str
) -> dict[str, Mapping[str, Any]]:
    indexed: dict[str, Mapping[str, Any]] = {}
    for row in rows:
        player_id = _player_id(row, name)
        if player_id in indexed:
            raise LiveInputError(f"{name} player IDs must be unique")
        indexed[player_id] = row
    return indexed


def _is_complete_hitter_profile(row: Mapping[str, Any]) -> bool:
    expected_pa = _profile_number(row.get("expected_pa"))
    if expected_pa is None or expected_pa <= 0:
        return False
    for field in _RATE_FIELDS:
        value = _profile_number(row.get(field))
        if value is None or not 0.0 <= value <= 1.0:
            return False
    return True


def _profile_number(value: Any) -> float | None:
    if type(value) not in (int, float):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _player_id(row: Mapping[str, Any], name: str) -> str:
    value = row.get("player_id")
    if not isinstance(value, str) or not value.strip():
        raise LiveInputError(f"{name} player_id must be a non-empty string")
    return value.strip()


def _slot(row: Mapping[str, Any], name: str) -> int:
    value = row.get("slot", row.get("lineup_slot"))
    if type(value) is not int or not 1 <= value <= _LINEUP_SIZE:
        raise LiveInputError(f"{name} slot must be an integer from 1 through 9")
    return value


def _visual_evidence(
    row: Mapping[str, Any] | None, player_id: str
) -> dict[str, Any]:
    if row is None:
        return {
            "pitch_avg": None,
            "velocity_avg": None,
            "pitch_opportunities": 0,
            "velocity_opportunities": 0,
            "secured": False,
        }
    pitch_avg, pitch_opportunities = _response_aggregate(
        row,
        array_key="pitch_responses",
        average_keys=("pitch_avg", "pitch_type_avg", "pitch_response_avg"),
        opportunity_keys=(
            "pitch_response_sample_sum",
            "pitch_sample",
            "pitch_opportunities",
        ),
        label=f"visual_players.{player_id}.pitch",
    )
    velocity_avg, velocity_opportunities = _response_aggregate(
        row,
        array_key="velocity_responses",
        average_keys=("velocity_avg", "velocity_response_avg"),
        opportunity_keys=(
            "velocity_response_sample_sum",
            "velocity_sample",
            "velocity_opportunities",
        ),
        label=f"visual_players.{player_id}.velocity",
    )
    return {
        "pitch_avg": pitch_avg,
        "velocity_avg": velocity_avg,
        "pitch_opportunities": pitch_opportunities,
        "velocity_opportunities": velocity_opportunities,
        "secured": pitch_opportunities > 0 and velocity_opportunities > 0,
    }


def _response_aggregate(
    row: Mapping[str, Any],
    *,
    array_key: str,
    average_keys: tuple[str, ...],
    opportunity_keys: tuple[str, ...],
    label: str,
) -> tuple[float | None, int]:
    average = _first(row, *average_keys)
    opportunities = _first(row, *opportunity_keys)
    if average is not None or opportunities is not None:
        if opportunities is None:
            raise LiveInputError(f"{label} aggregate requires AVG and opportunities")
        count = _opportunities(opportunities, f"{label} opportunities")
        if count == 0:
            return None, 0
        if average is None:
            raise LiveInputError(f"{label} aggregate requires AVG and opportunities")
        return _rate(average, f"{label} AVG"), count

    responses = row.get(array_key, [])
    if not isinstance(responses, Sequence) or isinstance(
        responses, (str, bytes, bytearray)
    ):
        raise LiveInputError(f"{label} responses must be a sequence")
    weighted_sum = 0.0
    total = 0
    for response in responses:
        if not isinstance(response, Mapping):
            raise LiveInputError(f"{label} response rows must be mappings")
        response_opportunities = _opportunities(
            _first(response, "opportunities", "total", "abs"),
            f"{label} opportunities",
        )
        if response_opportunities == 0:
            continue
        response_average = _rate(
            _first(response, "avg", "average", "AVG"), f"{label} AVG"
        )
        weighted_sum = math.fsum(
            (weighted_sum, response_average * response_opportunities)
        )
        total += response_opportunities
    return (weighted_sum / total if total else None), total


def _response_array(evidence: Mapping[str, Any], family: str) -> list[dict[str, Any]]:
    average = evidence[f"{family}_avg"]
    opportunities = evidence[f"{family}_opportunities"]
    if average is None or opportunities <= 0:
        return []
    label_key = "pitch_type" if family == "pitch" else "velocity_band"
    label = "opposing_starter_mix" if family == "pitch" else "opposing_starter_velocity"
    return [{label_key: label, "avg": average, "opportunities": opportunities}]


def _response_summary(
    *,
    ordered_lineup: Sequence[Mapping[str, Any]],
    secured_profiles: set[str],
    evidence: Mapping[str, Mapping[str, Any]],
    projection: Mapping[str, Any],
    response_prior: float,
) -> dict[str, Any]:
    batter_by_slot = {row["slot"]: row for row in projection["batters"]}
    report_rows = []
    good_hitters = []
    for lineup_row in ordered_lineup:
        slot = _slot(lineup_row, "lineup")
        player_id = _player_id(lineup_row, "lineup")
        response = evidence[player_id]
        batter = batter_by_slot[slot]
        report = {
            "player_id": player_id,
            "slot": slot,
            "expected_pa": batter["expected_pa"],
            **response,
        }
        report_rows.append(report)
        matchup = batter["matchup_response"]
        if (
            player_id in secured_profiles
            and response["secured"]
            and matchup["adjusted"] > response_prior
        ):
            good_hitters.append(
                {
                    "player_id": player_id,
                    "slot": slot,
                    "pitch_avg": response["pitch_avg"],
                    "velocity_avg": response["velocity_avg"],
                    "pitch_opportunities": response["pitch_opportunities"],
                    "velocity_opportunities": response["velocity_opportunities"],
                    "confidence": matchup["confidence"],
                    "adjusted_response": matchup["adjusted"],
                }
            )
    good_hitters.sort(key=lambda row: row["adjusted_response"], reverse=True)
    return {
        "team_response_prior": response_prior,
        "full_lineup": _weighted_response_view(report_rows, response_prior),
        "top_six": _weighted_response_view(
            [row for row in report_rows if row["slot"] <= 6],
            response_prior,
        ),
        "good_hitters": good_hitters,
    }


def _weighted_response_view(
    rows: Sequence[Mapping[str, Any]], response_prior: float
) -> dict[str, Any]:
    return {
        "pitch_avg": _weighted_optional(rows, "pitch_avg", response_prior),
        "velocity_avg": _weighted_optional(
            rows, "velocity_avg", response_prior
        ),
    }


def _weighted_optional(
    rows: Sequence[Mapping[str, Any]], field: str, response_prior: float
) -> float:
    total_weight = sum(row["expected_pa"] for row in rows)
    if total_weight <= 0:
        return response_prior
    return math.fsum(
        (response_prior if row[field] is None else row[field]) * row["expected_pa"]
        for row in rows
    ) / total_weight


def _compile_cycle(
    raw: Mapping[str, Any] | None, live_config: Any
) -> tuple[dict[str, Any], tuple[str, ...]]:
    minimum_pa = _config_int(
        live_config,
        ("cycle_minimum_plate_appearances", "cycle_min_pa"),
        "cycle_minimum_plate_appearances",
        minimum=1,
    )
    prior_pa = _config_number(
        live_config,
        ("cycle_prior_plate_appearances",),
        "cycle_prior_plate_appearances",
        positive=True,
    )
    traffic_cap = _config_number(
        live_config,
        ("cycle_max_traffic_adjustment",),
        "cycle_max_traffic_adjustment",
        nonnegative=True,
    )
    damage_cap = _config_number(
        live_config,
        ("cycle_max_damage_adjustment",),
        "cycle_max_damage_adjustment",
        nonnegative=True,
    )
    if raw is None or raw == {}:
        empty = _empty_recency()
        return (
            {
                "method": "single_ewma_residual",
                "traffic_adjustment": 0.0,
                "damage_adjustment": 0.0,
                "split_reliability": 0.0,
                "overall": {"traffic": empty, "damage": empty},
                "opposing_hand": None,
            },
            ("missing_batting_cycle",),
        )
    if not isinstance(raw, Mapping):
        raise LiveInputError("batting_cycle must be a mapping")

    overall_scope = raw.get("overall", raw)
    if not isinstance(overall_scope, Mapping):
        raise LiveInputError("batting_cycle overall scope must be a mapping")
    overall = {
        metric: _metric_recency(overall_scope, metric, minimum_pa)
        for metric in ("traffic", "damage")
    }
    split_scope = _first(raw, "opposing_hand", "opponent_hand", "hand_split", "split")
    split = None
    split_pa = 0
    if split_scope is not None:
        if not isinstance(split_scope, Mapping):
            raise LiveInputError("batting_cycle opposing-hand scope must be a mapping")
        split = {
            metric: _metric_recency(split_scope, metric, minimum_pa)
            for metric in ("traffic", "damage")
        }
        split_pa = _season_opportunities(split_scope)
    reliability = _stable_reliability(split_pa, prior_pa) if split is not None else 0.0

    residuals = {}
    for metric in ("traffic", "damage"):
        overall_residual = overall[metric]["ewma_residual"]
        split_residual = (
            split[metric]["ewma_residual"] if split is not None else overall_residual
        )
        residuals[metric] = math.fsum(
            (
                overall_residual * (1.0 - reliability),
                split_residual * reliability,
            )
        )
    return (
        {
            "method": "single_ewma_residual",
            "traffic_adjustment": _clamp(
                residuals["traffic"], -traffic_cap, traffic_cap
            ),
            "damage_adjustment": _clamp(
                residuals["damage"], -damage_cap, damage_cap
            ),
            "split_reliability": reliability,
            "overall": overall,
            "opposing_hand": split,
        },
        (),
    )


def _metric_recency(
    scope: Mapping[str, Any], metric: str, minimum_pa: int
) -> dict[str, Any]:
    change_key = f"{metric}_change"
    rate_key = f"{metric}_rate"
    if change_key in scope or rate_key in scope:
        current = _rate(scope.get(rate_key), f"batting_cycle.{rate_key}")
        change = _finite_number(
            scope.get(change_key, 0.0), f"batting_cycle.{change_key}"
        )
        baseline = current - change
        if not 0.0 <= baseline <= 1.0:
            raise LiveInputError(f"batting_cycle {metric} season baseline is invalid")
        opportunities = _opportunities(
            _first(scope, "plate_appearances", "opportunities", "pa"),
            "batting_cycle plate appearances",
        )
        return build_recency_features(
            season={"rate": baseline, "opportunities": opportunities},
            windows={
                "current": {
                    "rate": current,
                    "opportunities": opportunities,
                    "days_ago": 0,
                }
            },
            half_life_days=_EWMA_HALF_LIFE_DAYS,
            minimum_opportunities=minimum_pa,
        )

    season = scope.get("season")
    if not isinstance(season, Mapping):
        raise LiveInputError(f"batting_cycle {metric} requires a season mapping")
    season_input = _cycle_rate_input(season, metric, "season")
    raw_windows = scope.get("windows")
    if raw_windows is None:
        raw_windows = {
            key: value
            for key, value in scope.items()
            if key != "season" and isinstance(value, Mapping)
        }
    if not isinstance(raw_windows, Mapping):
        raise LiveInputError("batting_cycle windows must be a mapping")
    windows = {}
    for label, value in raw_windows.items():
        if not isinstance(label, str) or not isinstance(value, Mapping):
            raise LiveInputError("batting_cycle window entries must be named mappings")
        if not _has_cycle_metric(value, metric):
            continue
        canonical_label = _canonical_window_label(label)
        if canonical_label in windows:
            raise LiveInputError("batting_cycle window labels must be unique")
        windows[canonical_label] = _cycle_rate_input(value, metric, label)
    windows = _disjoint_cycle_windows(
        windows,
        season_opportunities=season_input["opportunities"],
        minimum_opportunities=minimum_pa,
    )
    return build_recency_features(
        season=season_input,
        windows=windows,
        half_life_days=_EWMA_HALF_LIFE_DAYS,
        minimum_opportunities=minimum_pa,
    )


def _disjoint_cycle_windows(
    windows: Mapping[str, Mapping[str, Any]],
    *,
    season_opportunities: int,
    minimum_opportunities: int,
) -> dict[str, dict[str, Any]]:
    cumulative = sorted(
        (
            (days, label, dict(row))
            for label, row in windows.items()
            if (days := _cycle_window_days(label)) is not None
        ),
        reverse=True,
    )
    if not cumulative:
        return {label: dict(row) for label, row in windows.items()}
    if cumulative[0][2]["opportunities"] > season_opportunities:
        raise LiveInputError(
            "cumulative cycle opportunities cannot exceed season opportunities"
        )
    for wider, narrower in zip(cumulative, cumulative[1:]):
        _cumulative_cycle_difference(wider[2], narrower[2])

    report_only_three_day = None
    modeled = []
    for days, label, row in cumulative:
        if days == 3 and row["opportunities"] < minimum_opportunities:
            report_only_three_day = (label, row)
        else:
            modeled.append((days, label, row))

    disjoint = {
        label: dict(row)
        for label, row in windows.items()
        if _cycle_window_days(label) is None
    }
    for wider, narrower in zip(modeled, modeled[1:]):
        row = _cumulative_cycle_difference(wider[2], narrower[2])
        if row is not None:
            disjoint[wider[1]] = row
    if modeled:
        disjoint[modeled[-1][1]] = dict(modeled[-1][2])
    if report_only_three_day is not None:
        disjoint[report_only_three_day[0]] = dict(report_only_three_day[1])
    return disjoint


def _cumulative_cycle_difference(
    wider: Mapping[str, Any], narrower: Mapping[str, Any]
) -> dict[str, Any] | None:
    opportunities = wider["opportunities"] - narrower["opportunities"]
    numerator = math.fsum(
        (
            wider["rate"] * wider["opportunities"],
            -narrower["rate"] * narrower["opportunities"],
        )
    )
    tolerance = 1e-12 * max(
        1.0,
        wider["opportunities"],
        abs(wider["rate"] * wider["opportunities"]),
        abs(narrower["rate"] * narrower["opportunities"]),
    )
    if opportunities < 0:
        raise LiveInputError(
            "cumulative cycle opportunities must decrease with shorter windows"
        )
    if numerator < -tolerance or numerator > opportunities + tolerance:
        raise LiveInputError("cumulative cycle weighted numerators are incoherent")
    if opportunities == 0:
        if abs(numerator) > tolerance:
            raise LiveInputError(
                "cumulative cycle identical opportunities require identical rates"
            )
        return None
    result = dict(wider)
    result["rate"] = _clamp(numerator / opportunities, 0.0, 1.0)
    result["opportunities"] = opportunities
    return result


def _cycle_window_days(label: str) -> int | None:
    normalized = label.lower().replace("-", "").replace("_", "").replace(" ", "")
    if normalized.endswith("days"):
        normalized = normalized[:-1]
    if not normalized.endswith("day"):
        return None
    digits = normalized[:-3]
    return int(digits) if digits.isdigit() else None


def _cycle_rate_input(
    row: Mapping[str, Any], metric: str, label: str
) -> dict[str, Any]:
    nested = row.get(metric)
    source = nested if isinstance(nested, Mapping) else row
    rate_value = _first(source, f"{metric}_rate", "rate", "avg", "observed")
    opportunities = _opportunities(
        _first(source, "plate_appearances", "opportunities", "pa", "n", "sample"),
        f"batting_cycle {label} opportunities",
    )
    result = {
        "rate": _rate(rate_value, f"batting_cycle {label} {metric} rate"),
        "opportunities": opportunities,
    }
    days_ago = row.get("days_ago")
    if days_ago is not None:
        result["days_ago"] = max(
            0.0, _finite_number(days_ago, f"batting_cycle {label} days_ago")
        )
    return result


def _has_cycle_metric(row: Mapping[str, Any], metric: str) -> bool:
    return metric in row or f"{metric}_rate" in row


def _canonical_window_label(value: str) -> str:
    normalized = value.lower().replace("-", "").replace("_", "").replace(" ", "")
    if normalized in {"3d", "3day", "3days", "threeday", "threedays"}:
        return "3day"
    if normalized in {"7d", "7day", "7days", "week", "weekly"}:
        return "7day"
    if normalized in {"30d", "30day", "30days", "month", "monthly"}:
        return "30day"
    return value


def _season_opportunities(scope: Mapping[str, Any]) -> int:
    season = scope.get("season")
    source = season if isinstance(season, Mapping) else scope
    nested = source.get("traffic")
    source = nested if isinstance(nested, Mapping) else source
    return _opportunities(
        _first(source, "plate_appearances", "opportunities", "pa", "n", "sample"),
        "batting_cycle opposing-hand season opportunities",
    )


def _empty_recency() -> dict[str, Any]:
    return {
        "season_baseline": 0.0,
        "ewma_residual": 0.0,
        "opportunities": 0,
        "uncertainty": 1.0,
        "three_day_descriptive": None,
        "three_day_model_eligible": False,
    }


def _team_response_prior(priors: Any) -> float:
    means = getattr(priors, "label_means", priors)
    if not isinstance(means, Mapping):
        raise LiveInputError("priors must provide fitted label means")
    team = means.get("team-game-segment", {})
    if not isinstance(team, Mapping):
        raise LiveInputError("team-game-segment priors must be a mapping")
    for key in ("response", "response_rate", "matchup_response"):
        if key in team:
            return _rate(team[key], f"team-game-segment.{key}")
    return float(_DEFAULT_LEAGUE["response"])


def _response_prior_strength(priors: Any) -> float:
    value = getattr(priors, "response_prior_strength", None)
    if value is None and isinstance(priors, Mapping):
        value = priors.get("response_prior_strength", 40.0)
    return _positive_number(value, "response prior strength")


def _config_int(
    config: Any,
    names: tuple[str, ...],
    label: str,
    *,
    minimum: int,
    maximum: int | None = None,
) -> int:
    value = _config_raw(config, names, label)
    if type(value) is not int or value < minimum or (
        maximum is not None and value > maximum
    ):
        raise LiveInputError(f"{label} is invalid")
    return value


def _config_number(
    config: Any,
    names: tuple[str, ...],
    label: str,
    *,
    positive: bool = False,
    nonnegative: bool = False,
) -> float:
    value = _finite_number(_config_raw(config, names, label), label)
    if positive and value <= 0:
        raise LiveInputError(f"{label} must be positive")
    if nonnegative and value < 0:
        raise LiveInputError(f"{label} must be nonnegative")
    return value


def _config_raw(config: Any, names: tuple[str, ...], label: str) -> Any:
    for name in names:
        if isinstance(config, Mapping) and name in config:
            return config[name]
        if hasattr(config, name):
            return getattr(config, name)
    raise LiveInputError(f"live_config is missing {label}")


def _stable_reliability(opportunities: int, prior: float) -> float:
    scale = max(float(opportunities), prior)
    denominator = opportunities / scale + prior / scale
    return (opportunities / scale) / denominator


def _opportunities(value: Any, name: str) -> int:
    if type(value) is not int or value < 0:
        raise LiveInputError(f"{name} must be a nonnegative integer")
    try:
        finite = math.isfinite(float(value))
    except OverflowError as error:
        raise LiveInputError(f"{name} must be finite") from error
    if not finite:
        raise LiveInputError(f"{name} must be finite")
    return value


def _positive_number(value: Any, name: str) -> float:
    number = _finite_number(value, name)
    if number <= 0:
        raise LiveInputError(f"{name} must be positive")
    return number


def _finite_number(value: Any, name: str) -> float:
    if type(value) not in (int, float):
        raise LiveInputError(f"{name} must be a finite number")
    try:
        number = float(value)
    except OverflowError as error:
        raise LiveInputError(f"{name} must be a finite number") from error
    if not math.isfinite(number):
        raise LiveInputError(f"{name} must be a finite number")
    return number


def _rate(value: Any, name: str) -> float:
    number = _finite_number(value, name)
    if not 0.0 <= number <= 1.0:
        raise LiveInputError(f"{name} must be between 0 and 1")
    return number


def _first(row: Mapping[str, Any], *names: str) -> Any:
    for name in names:
        if name in row:
            return row[name]
    return None


def _bounded(value: float) -> float:
    return _clamp(float(value), 0.0, 1.0)


def _clamp(value: float, low: float, high: float) -> float:
    if not math.isfinite(float(value)):
        raise LiveInputError("bounded value must be finite")
    return max(low, min(high, float(value)))
