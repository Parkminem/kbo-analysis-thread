"""Source-backed evidence for the starter-to-bullpen handoff cluster."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
import math
from typing import Any

from .bullpen import BULLPEN_TIERS, normalize_reliever_role


HANDOFF_SOURCE_SCHEMA = "bullpen-handoff-source.v1"
FROZEN_TRAINING_LEAGUE_IR_SCORE_RATE = 0.30
_KST_OFFSET = timedelta(hours=9)
_MAX_BULLPEN_COUNT = 1_000_000
_SOURCE_FIELDS = frozenset({"schema_version", "team_id", "as_of", "relievers"})
_RELIEVER_FIELDS = frozenset(
    {
        "player_id",
        "role",
        "tier",
        "component_quality",
        "availability_probability",
        "average_entry_inning",
        "recent_appearances",
        "season_inherited_runners",
        "season_inherited_runners_scored",
        "inherited_runner_fields_observed",
    }
)
_APPEARANCE_FIELDS = frozenset(
    {
        "days_ago",
        "pitches",
        "entered_with_runners",
        "inherited_runners_scored",
    }
)
_LEGACY_ROLE_TIER_ALIASES = {
    "A": "closer",
    "B": "trusted_bridge",
    "C": "middle",
    "D": "low_leverage",
    "core": "closer",
    "bridge": "trusted_bridge",
    "middle": "middle",
    "low": "low_leverage",
}
_SOURCE_ROLE_TIERS = {
    "closer": "A",
    "fireman": "A",
    "high_leverage": "A",
    "primary_setup": "A",
    "setup": "A",
    "trusted_bridge": "B",
    "middle": "C",
    "long": "C",
    "bulk": "C",
    "conditional": "C",
    "mop_up": "D",
    "low_leverage": "D",
}


class HandoffEvidenceError(ValueError):
    """Raised when handoff evidence cannot be compiled safely."""


def compile_handoff_evidence(
    starter: Any, bullpen_source: Any, priors: Any
) -> dict[str, Any]:
    """Compile evidence only; Task 6 remains responsible for residual fitting."""

    expected_outs = _number(_value(starter, "expected_outs"), "expected_outs")
    if not 0.0 <= expected_outs <= 27.0:
        raise HandoffEvidenceError("expected_outs must be between 0 and 27")
    inning = _handoff_inning(expected_outs)
    if not isinstance(bullpen_source, Mapping):
        raise HandoffEvidenceError("bullpen handoff source must be a mapping")
    has_source_schema = "schema_version" in bullpen_source
    source_schema = bullpen_source.get("schema_version")
    first_pitch_raw = _value(starter, "scheduled_first_pitch")
    first_pitch = (
        None
        if first_pitch_raw is None
        else _kst_datetime(first_pitch_raw, "scheduled_first_pitch")
    )
    league_rate = _prior_rate(
        priors,
        "league_inherited_runner_score_rate",
        FROZEN_TRAINING_LEAGUE_IR_SCORE_RATE,
    )
    prior_strength = _positive_prior(
        priors, "inherited_runner_prior_strength", 10.0
    )
    prior_availability = _prior_rate(
        priors, "prior_candidate_availability", 0.65
    )
    prior_quality = _prior_rate(priors, "prior_candidate_quality", 0.50)

    if not has_source_schema:
        _validate_legacy_source(bullpen_source)
        return _prior_only_cluster(
            inning,
            first_pitch,
            league_rate,
            prior_availability,
            prior_quality,
        )
    if source_schema != HANDOFF_SOURCE_SCHEMA:
        raise HandoffEvidenceError("bullpen handoff source schema_version is invalid")
    if first_pitch is None:
        raise HandoffEvidenceError(
            "scheduled_first_pitch is required for source-backed handoff evidence"
        )

    expected_team_id = _text(_value(starter, "team_id"), "starter team_id")
    normalized_source = _normalize_source(bullpen_source, first_pitch)
    if normalized_source["team_id"] != expected_team_id:
        raise HandoffEvidenceError(
            "starter team_id must match bullpen handoff source team_id"
        )
    tier_mixture = _tier_mixture(priors, inning["tier_mixture_inning"])
    candidates = [
        _candidate(row, first_pitch, league_rate, prior_strength)
        for row in normalized_source["relievers"]
        if row["availability_probability"] > 0.0
    ]
    candidates.sort(
        key=lambda row: (
            -tier_mixture[row["tier"]],
            abs(row["average_entry_inning"] - inning["projected_handoff_inning"]),
            -(row["availability_probability"] * row["component_quality"]),
            row["player_id"],
        )
    )
    selected = candidates[:2]
    pair = list(selected)
    while len(pair) < 2:
        pair.append(
            _prior_candidate(league_rate, prior_availability, prior_quality)
        )

    quality_values = [
        row["availability_probability"] * row["component_quality"] for row in pair
    ]
    candidate_rates = [float(row["shrunk_inherited_runner_rate"]) for row in pair]
    observed_candidates = [row for row in selected if row["inherited_runner_fields_observed"]]
    inherited_sample = sum(
        int(row["recent_entered_with_runners"] or 0) for row in observed_candidates
    )
    total_quality = sum(quality_values)
    if all(rate == candidate_rates[0] for rate in candidate_rates[1:]):
        inherited_rate = candidate_rates[0]
    elif total_quality > 0.0:
        inherited_rate = sum(
            rate * quality for rate, quality in zip(candidate_rates, quality_values)
        ) / total_quality
    else:
        inherited_rate = sum(candidate_rates) / len(candidate_rates)
    candidate_prior_sources = {
        str(row["inherited_runner_prior_source"]) for row in pair
    }
    prior_source = (
        "training_league"
        if candidate_prior_sources == {"training_league"}
        else "candidate_pair_shrunk"
    )

    confidence = 0.80 if len(selected) == 2 else 0.50 if len(selected) == 1 else 0.20
    if len(observed_candidates) < len(selected):
        confidence *= 0.80
    evidence = {
        **inning,
        "team_id": normalized_source["team_id"],
        "window_as_of": first_pitch.isoformat(),
        "source_as_of": normalized_source["as_of"].isoformat(),
        "season_role_quality_as_of": normalized_source["as_of"].isoformat(),
        "workload_window": _window(first_pitch, 3),
        "inherited_runner_window": _window(first_pitch, 30),
        "eligible_bridge_relief_count": len(candidates),
        "eligible_player_ids": [row["player_id"] for row in candidates],
        "candidate_pair": pair,
        "replacement_quality_drop": max(0.0, quality_values[0] - quality_values[1]),
        "inherited_runner_sample": inherited_sample,
        "inherited_runner_fields_observed": bool(observed_candidates),
        "inherited_runner_rate": inherited_rate,
        "inherited_runner_prior_source": prior_source,
    }
    return _cluster("source_backed", confidence, evidence)


def _validate_legacy_source(source: Mapping[str, Any]) -> None:
    _text(source.get("team_id"), "legacy bullpen handoff source team_id")
    raw_relievers = source.get("relievers")
    if not isinstance(raw_relievers, Sequence) or isinstance(
        raw_relievers, (str, bytes, bytearray)
    ):
        raise HandoffEvidenceError(
            "legacy bullpen handoff relievers must be a sequence"
        )
    if not raw_relievers:
        raise HandoffEvidenceError(
            "legacy bullpen handoff relievers must be non-empty"
        )
    if len(raw_relievers) > 100:
        raise HandoffEvidenceError("legacy bullpen handoff relievers exceed safe limit")
    player_ids = []
    for row in raw_relievers:
        if not isinstance(row, Mapping):
            raise HandoffEvidenceError(
                "legacy bullpen handoff reliever must be a mapping"
            )
        player_id = _text(
            row.get("player_id"), "legacy bullpen handoff reliever player_id"
        )
        player_ids.append(player_id)
        tier_role = None
        raw_tier = row.get("role_tier")
        if raw_tier is not None:
            if type(raw_tier) is not str or not raw_tier.strip():
                raise HandoffEvidenceError(
                    f"legacy bullpen handoff reliever {player_id} role_tier is invalid"
                )
            tier_key = raw_tier.strip()
            tier_role = _LEGACY_ROLE_TIER_ALIASES.get(
                tier_key.upper(), _LEGACY_ROLE_TIER_ALIASES.get(tier_key.lower())
            )
            if tier_role is None:
                raise HandoffEvidenceError(
                    f"legacy bullpen handoff reliever {player_id} role_tier is invalid"
                )
        role = row.get("role")
        if role is None:
            role = tier_role
        if type(role) is not str or not role.strip():
            raise HandoffEvidenceError(
                f"legacy bullpen handoff reliever {player_id} role evidence is required"
            )
        try:
            normalize_reliever_role(role)
        except ValueError as error:
            raise HandoffEvidenceError(
                f"legacy bullpen handoff reliever {player_id} role is invalid"
            ) from error
    if len(player_ids) != len(set(player_ids)):
        raise HandoffEvidenceError(
            "legacy bullpen handoff player_id values must be unique"
        )


def _normalize_source(source: Mapping[str, Any], first_pitch: datetime) -> dict[str, Any]:
    _closed_fields(source, _SOURCE_FIELDS, "bullpen handoff source")
    team_id = _text(source.get("team_id"), "team_id")
    as_of = _kst_datetime(source.get("as_of"), "bullpen handoff source as_of")
    if as_of >= first_pitch:
        raise HandoffEvidenceError("bullpen handoff source as_of must be before first pitch")
    raw_relievers = source.get("relievers")
    if not isinstance(raw_relievers, Sequence) or isinstance(
        raw_relievers, (str, bytes, bytearray)
    ):
        raise HandoffEvidenceError("bullpen handoff relievers must be a sequence")
    if len(raw_relievers) > 100:
        raise HandoffEvidenceError("bullpen handoff relievers exceed safe limit")
    relievers = [_normalize_reliever(row) for row in raw_relievers]
    for reliever in relievers:
        for appearance in reliever["recent_appearances"]:
            try:
                appearance_date = first_pitch.date() - timedelta(
                    days=appearance["days_ago"]
                )
            except OverflowError as error:
                raise HandoffEvidenceError(
                    "recent appearance days_ago exceeds supported date range"
                ) from error
            if appearance_date >= as_of.date():
                raise HandoffEvidenceError(
                    "recent appearance date must be before source as_of date"
                )
    player_ids = [row["player_id"] for row in relievers]
    if len(player_ids) != len(set(player_ids)):
        raise HandoffEvidenceError("bullpen handoff player_id values must be unique")
    return {"team_id": team_id, "as_of": as_of, "relievers": relievers}


def _normalize_reliever(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise HandoffEvidenceError("bullpen handoff reliever must be a mapping")
    _closed_fields(raw, _RELIEVER_FIELDS, "bullpen handoff reliever")
    player_id = _text(raw.get("player_id"), "player_id")
    role = _text(raw.get("role"), f"reliever {player_id} role")
    try:
        canonical_role = normalize_reliever_role(role)
    except ValueError as error:
        raise HandoffEvidenceError(f"reliever {player_id} role is invalid") from error
    if canonical_role != role:
        raise HandoffEvidenceError(f"reliever {player_id} role must be canonical")
    tier = _text(raw.get("tier"), f"reliever {player_id} tier")
    if tier not in BULLPEN_TIERS:
        raise HandoffEvidenceError(f"reliever {player_id} tier is invalid")
    if tier != _SOURCE_ROLE_TIERS[canonical_role]:
        raise HandoffEvidenceError(
            f"reliever {player_id} role and tier are inconsistent"
        )
    quality = _rate(raw.get("component_quality"), f"reliever {player_id} component_quality")
    availability = _rate(
        raw.get("availability_probability"),
        f"reliever {player_id} availability_probability",
    )
    entry = _number(raw.get("average_entry_inning"), f"reliever {player_id} average_entry_inning")
    if not 1.0 <= entry <= 9.0:
        raise HandoffEvidenceError(
            f"reliever {player_id} average_entry_inning must be between 1 and 9"
        )
    observed = raw.get("inherited_runner_fields_observed")
    if type(observed) is not bool:
        raise HandoffEvidenceError(
            f"reliever {player_id} inherited_runner_fields_observed must be boolean"
        )
    recent_raw = raw.get("recent_appearances")
    if not isinstance(recent_raw, Sequence) or isinstance(
        recent_raw, (str, bytes, bytearray)
    ):
        raise HandoffEvidenceError(
            f"reliever {player_id} recent_appearances must be a sequence"
        )
    if len(recent_raw) > 100:
        raise HandoffEvidenceError("recent_appearances exceed safe limit")
    recent = [_normalize_appearance(row, player_id, observed) for row in recent_raw]
    if observed:
        season_inherited = _count(
            raw.get("season_inherited_runners"),
            f"reliever {player_id} season_inherited_runners",
        )
        season_scored = _count(
            raw.get("season_inherited_runners_scored"),
            f"reliever {player_id} season_inherited_runners_scored",
        )
        if season_scored > season_inherited:
            raise HandoffEvidenceError("season inherited runners scored cannot exceed inherited runners")
        recent_inherited = sum(
            row["entered_with_runners"] for row in recent if row["days_ago"] <= 30
        )
        recent_scored = sum(
            row["inherited_runners_scored"] for row in recent if row["days_ago"] <= 30
        )
        if recent_inherited > season_inherited or recent_scored > season_scored:
            raise HandoffEvidenceError("recent inherited-runner counts cannot exceed season counts")
    else:
        season_inherited = raw.get("season_inherited_runners")
        season_scored = raw.get("season_inherited_runners_scored")
        if season_inherited is not None or season_scored is not None:
            raise HandoffEvidenceError("unobserved season inherited-runner fields must be null")
    return {
        "player_id": player_id,
        "role": canonical_role,
        "tier": tier,
        "component_quality": quality,
        "availability_probability": availability,
        "average_entry_inning": entry,
        "recent_appearances": recent,
        "season_inherited_runners": season_inherited,
        "season_inherited_runners_scored": season_scored,
        "inherited_runner_fields_observed": observed,
    }


def _normalize_appearance(raw: Any, player_id: str, observed: bool) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise HandoffEvidenceError("recent appearance must be a mapping")
    _closed_fields(raw, _APPEARANCE_FIELDS, "recent appearance")
    days_ago = _count(raw.get("days_ago"), f"reliever {player_id} days_ago")
    if days_ago < 1:
        raise HandoffEvidenceError("recent appearance days_ago must be at least 1")
    pitches = _count(raw.get("pitches"), f"reliever {player_id} pitches")
    if observed:
        entered = _count(
            raw.get("entered_with_runners"),
            f"reliever {player_id} entered_with_runners",
        )
        scored = _count(
            raw.get("inherited_runners_scored"),
            f"reliever {player_id} inherited_runners_scored",
        )
        if scored > entered:
            raise HandoffEvidenceError("inherited runners scored cannot exceed entered with runners")
    else:
        entered = raw.get("entered_with_runners")
        scored = raw.get("inherited_runners_scored")
        if entered is not None or scored is not None:
            raise HandoffEvidenceError("unobserved recent inherited-runner fields must be null")
    return {
        "days_ago": days_ago,
        "pitches": pitches,
        "entered_with_runners": entered,
        "inherited_runners_scored": scored,
    }


def _candidate(
    row: Mapping[str, Any],
    first_pitch: datetime,
    league_rate: float,
    prior_strength: float,
) -> dict[str, Any]:
    workload = [item for item in row["recent_appearances"] if item["days_ago"] <= 3]
    recent = [item for item in row["recent_appearances"] if item["days_ago"] <= 30]
    observed = bool(row["inherited_runner_fields_observed"])
    if observed:
        recent_entered = sum(item["entered_with_runners"] for item in recent)
        recent_scored = sum(item["inherited_runners_scored"] for item in recent)
        season_inherited = int(row["season_inherited_runners"])
        season_scored = int(row["season_inherited_runners_scored"])
        if season_inherited > 0:
            prior_rate = season_scored / season_inherited
            prior_source = "season_to_date"
        else:
            prior_rate = league_rate
            prior_source = "training_league_no_season_exposure"
        shrunk = (recent_scored + prior_strength * prior_rate) / (
            recent_entered + prior_strength
        )
    else:
        recent_entered = None
        recent_scored = None
        season_inherited = None
        season_scored = None
        prior_rate = league_rate
        prior_source = "training_league"
        shrunk = league_rate
    return {
        "player_id": row["player_id"],
        "role": row["role"],
        "tier": row["tier"],
        "component_quality": row["component_quality"],
        "availability_probability": row["availability_probability"],
        "average_entry_inning": row["average_entry_inning"],
        "workload_pitches_previous_3_days": sum(item["pitches"] for item in workload),
        "inherited_runner_appearances_previous_30_days": len(recent),
        "recent_entered_with_runners": recent_entered,
        "recent_inherited_runners_scored": recent_scored,
        "season_inherited_runners": season_inherited,
        "season_inherited_runners_scored": season_scored,
        "inherited_runner_fields_observed": observed,
        "inherited_runner_prior_source": prior_source,
        "shrunk_inherited_runner_rate": shrunk,
        "window_as_of": first_pitch.isoformat(),
        "prior_only": False,
    }


def _prior_candidate(rate: float, availability: float, quality: float) -> dict[str, Any]:
    return {
        "player_id": None,
        "role": None,
        "tier": None,
        "component_quality": quality,
        "availability_probability": availability,
        "average_entry_inning": None,
        "workload_pitches_previous_3_days": 0,
        "inherited_runner_appearances_previous_30_days": 0,
        "recent_entered_with_runners": None,
        "recent_inherited_runners_scored": None,
        "season_inherited_runners": None,
        "season_inherited_runners_scored": None,
        "inherited_runner_fields_observed": False,
        "inherited_runner_prior_source": "training_league",
        "shrunk_inherited_runner_rate": rate,
        "window_as_of": None,
        "prior_only": True,
    }


def _prior_only_cluster(
    inning: Mapping[str, Any],
    first_pitch: datetime | None,
    rate: float,
    availability: float,
    quality: float,
) -> dict[str, Any]:
    pair = [
        _prior_candidate(rate, availability, quality),
        _prior_candidate(rate, availability, quality),
    ]
    evidence = {
        **inning,
        "window_as_of": None if first_pitch is None else first_pitch.isoformat(),
        "source_as_of": None,
        "season_role_quality_as_of": None,
        "workload_window": None if first_pitch is None else _window(first_pitch, 3),
        "inherited_runner_window": None if first_pitch is None else _window(first_pitch, 30),
        "eligible_bridge_relief_count": 0,
        "eligible_player_ids": [],
        "candidate_pair": pair,
        "replacement_quality_drop": 0.0,
        "inherited_runner_sample": 0,
        "inherited_runner_fields_observed": False,
        "inherited_runner_rate": rate,
        "inherited_runner_prior_source": "training_league",
    }
    return _cluster("prior_only", 0.0, evidence)


def _cluster(status: str, confidence: float, evidence: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "status": status,
        "residual_mean_delta_runs": 0.0,
        "residual_sigma_delta": 0.0,
        "residual_upper_tail_probability": 0.0,
        "residual_cluster_increment_runs": 0.0,
        "confidence": confidence,
        "evidence": dict(evidence),
    }


def _handoff_inning(expected_outs: float) -> dict[str, Any]:
    completed = math.floor(expected_outs / 3.0)
    projected = max(1, min(9, completed + 1))
    recorded = expected_outs - 3.0 * completed
    remaining = 0.0 if expected_outs >= 27.0 else 3.0 - recorded
    mixture_inning = max(5, min(9, projected))
    return {
        "completed_innings": completed,
        "projected_handoff_inning": projected,
        "expected_outs_remaining": remaining,
        "tier_mixture_inning": mixture_inning,
        "early_entry": projected < 5,
    }


def _tier_mixture(priors: Any, inning: int) -> dict[str, float]:
    raw = _value(priors, "tier_appearance_probability")
    if raw is None:
        raw = _value(priors, "role_mixture")
    if not isinstance(raw, Mapping):
        raise HandoffEvidenceError("tier_appearance_probability prior is required")
    values = raw.get(inning, raw.get(str(inning)))
    if not isinstance(values, Mapping) or set(values) != set(BULLPEN_TIERS):
        raise HandoffEvidenceError("tier appearance mixture must contain tiers A-D")
    return {tier: _rate(values[tier], f"tier {tier} appearance probability") for tier in BULLPEN_TIERS}


def _window(first_pitch: datetime, days: int) -> dict[str, str]:
    end = first_pitch.date() - timedelta(days=1)
    start = first_pitch.date() - timedelta(days=days)
    return {"start": start.isoformat(), "end": end.isoformat(), "as_of": first_pitch.isoformat()}


def _closed_fields(value: Mapping[str, Any], expected: frozenset[str], label: str) -> None:
    actual = set(value)
    unknown = sorted(
        actual - expected,
        key=lambda item: (type(item).__name__, repr(item)),
    )
    missing = sorted(expected - actual)
    if unknown:
        fields = ", ".join(repr(item) for item in unknown)
        raise HandoffEvidenceError(f"{label} has unknown fields: {fields}")
    if missing:
        raise HandoffEvidenceError(f"{label} is missing fields: {', '.join(missing)}")


def _value(value: Any, name: str) -> Any:
    if isinstance(value, Mapping):
        return value.get(name)
    return getattr(value, name, None)


def _text(value: Any, label: str) -> str:
    if type(value) is not str or not value or value.strip() != value:
        raise HandoffEvidenceError(f"{label} must be non-empty canonical text")
    return value


def _number(value: Any, label: str) -> float:
    if type(value) not in (int, float):
        raise HandoffEvidenceError(f"{label} must be finite")
    try:
        result = float(value)
    except (OverflowError, TypeError, ValueError) as error:
        raise HandoffEvidenceError(f"{label} must be finite") from error
    if not math.isfinite(result):
        raise HandoffEvidenceError(f"{label} must be finite")
    return result


def _rate(value: Any, label: str) -> float:
    result = _number(value, label)
    if not 0.0 <= result <= 1.0:
        raise HandoffEvidenceError(f"{label} must be between 0 and 1")
    return result


def _count(value: Any, label: str) -> int:
    if type(value) is not int or not 0 <= value <= _MAX_BULLPEN_COUNT:
        raise HandoffEvidenceError(
            f"{label} must be an integer between 0 and {_MAX_BULLPEN_COUNT}"
        )
    return value


def _prior_rate(priors: Any, name: str, default: float) -> float:
    value = _value(priors, name)
    return _rate(default if value is None else value, name)


def _positive_prior(priors: Any, name: str, default: float) -> float:
    value = _value(priors, name)
    result = _number(default if value is None else value, name)
    if result <= 0:
        raise HandoffEvidenceError(f"{name} must be positive")
    return result


def _kst_datetime(value: Any, label: str) -> datetime:
    if isinstance(value, datetime):
        result = value
    elif type(value) is str:
        try:
            result = datetime.fromisoformat(value)
        except ValueError as error:
            raise HandoffEvidenceError(f"{label} must be an ISO datetime") from error
    else:
        raise HandoffEvidenceError(f"{label} must be an ISO datetime")
    if result.utcoffset() != _KST_OFFSET:
        raise HandoffEvidenceError(f"{label} must use KST +09:00")
    return result


__all__ = [
    "HANDOFF_SOURCE_SCHEMA",
    "HandoffEvidenceError",
    "compile_handoff_evidence",
]
