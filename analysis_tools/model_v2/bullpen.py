"""Explainable bullpen role, availability, and inning-exposure projections."""

from dataclasses import dataclass
import json
import math
from pathlib import Path
from typing import Any, Mapping, Sequence


BULLPEN_TIERS = ("A", "B", "C", "D")
_TIER_BASE_AVAILABILITY = {"A": 0.92, "B": 0.84, "C": 0.74, "D": 0.64}
_TIER_QUALITY_WEIGHT = {"A": 1.00, "B": 0.82, "C": 0.57, "D": 0.30}
_TIER_PENALTY_WEIGHT = {"A": 0.60, "B": 0.28, "C": 0.08, "D": 0.04}
_ROLE_ALIASES = {
    "closer": "closer",
    "closer_setup": "primary_setup",
    "fireman": "fireman",
    "high_leverage": "high_leverage",
    "primary_setup": "primary_setup",
    "setup": "setup",
    "trusted_bridge": "trusted_bridge",
    "bridge": "trusted_bridge",
    "middle": "middle",
    "middle_relief": "middle",
    "long": "long",
    "bulk": "bulk",
    "conditional": "conditional",
    "mop_up": "mop_up",
    "mopup": "mop_up",
    "low_leverage": "low_leverage",
}


@dataclass(frozen=True)
class RelieverAssessment:
    """Training-evidence role label and game-day workload state."""

    player_id: str
    tier: str
    evidence: tuple[str, ...]
    effective_date: str | None
    availability_probability: float
    uncertainty: float
    component_quality: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "player_id": self.player_id,
            "tier": self.tier,
            "evidence": list(self.evidence),
            "effective_date": self.effective_date,
            "availability_probability": self.availability_probability,
            "uncertainty": self.uncertainty,
            "component_quality": self.component_quality,
        }


@dataclass(frozen=True)
class BullpenProjection:
    team_id: str
    relievers: dict[str, RelieverAssessment]
    tier_appearance_probability: dict[int, dict[str, float]]
    expected_entry_inning: float
    bridge_quality: float
    late_quality: float
    low_leverage_exposure: float
    team_penalty: float
    uncertainty: float

    @property
    def role_mixture(self) -> dict[int, dict[str, float]]:
        return self.tier_appearance_probability

    @property
    def availability_penalty(self) -> float:
        return self.team_penalty

    def to_dict(self) -> dict[str, Any]:
        return {
            "team_id": self.team_id,
            "relievers": {key: value.to_dict() for key, value in self.relievers.items()},
            "tier_appearance_probability": {
                str(inning): dict(values)
                for inning, values in self.tier_appearance_probability.items()
            },
            "expected_entry_inning": self.expected_entry_inning,
            "bridge_quality": self.bridge_quality,
            "late_quality": self.late_quality,
            "low_leverage_exposure": self.low_leverage_exposure,
            "team_penalty": self.team_penalty,
            "availability_penalty": self.team_penalty,
            "uncertainty": self.uncertainty,
        }


@dataclass
class BullpenModel:
    """A frozen-in-practice, source-neutral model assembled from prior usage rows."""

    team_profiles: dict[str, dict[str, Any]]
    tier_priors: dict[str, float]
    uncertainty_prior: float

    def project(
        self,
        team: str | Mapping[str, Any],
        *,
        starter_exit: Mapping[str, Any] | None = None,
        game_script: Mapping[str, Any] | None = None,
    ) -> BullpenProjection:
        if isinstance(team, str):
            try:
                profile = self.team_profiles[team]
            except KeyError as exc:
                raise KeyError(f"unknown bullpen team ID: {team}") from exc
        else:
            profile = _normalize_team(team)
        assessments = {
            row["player_id"]: _assess_reliever(row, profile["effective_date"])
            for row in profile["relievers"]
        }
        exit_values = _starter_exit_values(starter_exit)
        script = _game_script_values(game_script)
        tier_availability = _tier_availability(assessments, self.tier_priors)
        mixture = _inning_mixture(tier_availability, exit_values, script)
        bridge_quality = _quality(assessments, ("A", "B"), (0.25, 0.75))
        late_quality = _quality(assessments, ("A", "B", "C"), (0.68, 0.24, 0.08))
        team_penalty = _team_penalty(assessments)
        low_exposure = _low_leverage_exposure(mixture, exit_values, script)
        uncertainty = _projection_uncertainty(
            assessments,
            self.uncertainty_prior,
            profile["usage_missing"],
            starter_exit,
            game_script,
        )
        return BullpenProjection(
            team_id=profile["team_id"],
            relievers=assessments,
            tier_appearance_probability=mixture,
            expected_entry_inning=5.0 + 1.8 * (1.0 - exit_values["early_exit"]),
            bridge_quality=bridge_quality,
            late_quality=late_quality,
            low_leverage_exposure=low_exposure,
            team_penalty=team_penalty,
            uncertainty=uncertainty,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "tier_priors": dict(self.tier_priors),
            "uncertainty_prior": self.uncertainty_prior,
            "teams": sorted(self.team_profiles),
        }


def load_bullpen_usage(path: str | Path) -> tuple[dict[str, Any], ...]:
    """Load team-grouped bullpen usage JSON without fitting on the audit window."""

    with Path(path).open(encoding="utf-8") as handle:
        payload = json.load(handle)
    teams = payload.get("teams", payload.get("rows", payload)) if isinstance(payload, Mapping) else payload
    if not isinstance(teams, Sequence) or isinstance(teams, (str, bytes)):
        raise ValueError("bullpen usage must contain a teams or rows list")
    return tuple(_normalize_team(team) for team in teams)


def fit_bullpen_model(rows: Sequence[Mapping[str, Any]] | Mapping[str, Any]) -> BullpenModel:
    """Assemble stable role priors from training usage and component evidence."""

    if isinstance(rows, Mapping):
        rows = rows.get("teams", rows.get("rows", ()))
    normalized = tuple(_normalize_team(row) for row in rows)
    if not normalized:
        raise ValueError("bullpen usage must contain at least one team")
    counts = {tier: 0 for tier in BULLPEN_TIERS}
    for team in normalized:
        for reliever in team["relievers"]:
            counts[_classify_tier(reliever)[0]] += 1
    total = sum(counts.values())
    priors = {tier: counts[tier] / total for tier in BULLPEN_TIERS} if total else {tier: 0.25 for tier in BULLPEN_TIERS}
    profiles = {team["team_id"]: team for team in normalized}
    uncertainty_prior = 0.10 + 1.0 / math.sqrt(max(1, total))
    return BullpenModel(profiles, priors, uncertainty_prior)


def project_bullpen(
    model: BullpenModel,
    team: str | Mapping[str, Any],
    *,
    starter_exit: Mapping[str, Any] | None = None,
    game_script: Mapping[str, Any] | None = None,
) -> BullpenProjection:
    return model.project(team, starter_exit=starter_exit, game_script=game_script)


def handoff_tier_mixture(
    projection: BullpenProjection, projected_handoff_inning: int
) -> dict[str, float]:
    """Return the existing tier mixture at the supported handoff inning."""

    if type(projected_handoff_inning) is not int:
        raise ValueError("projected handoff inning must be an integer")
    inning = max(5, min(9, projected_handoff_inning))
    return dict(projection.tier_appearance_probability[inning])


def classify_reliever_tier(reliever: Mapping[str, Any]) -> tuple[str, tuple[str, ...]]:
    """Return a tier and stable evidence labels from training role usage."""

    return _classify_tier(_normalize_reliever(reliever))


def normalize_reliever_role(role: Any) -> str:
    """Return the canonical form of a supported reliever role or alias."""

    if type(role) is not str:
        raise ValueError("reliever role must be text")
    normalized = _text(role)
    try:
        return _ROLE_ALIASES[normalized]
    except KeyError as error:
        raise ValueError(f"unknown reliever role: {role!r}") from error


def _normalize_team(team: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(team, Mapping):
        raise ValueError("each bullpen usage row must be an object")
    team_id = str(team.get("team_id", team.get("id", "unknown-team")))
    if not team_id:
        raise ValueError("bullpen team_id must be non-empty")
    effective_date = team.get("effective_date", team.get("as_of"))
    relievers = team.get("relievers", team.get("pitchers", ()))
    if not isinstance(relievers, Sequence) or isinstance(relievers, (str, bytes)):
        raise ValueError("bullpen relievers must be a list")
    return {
        "team_id": team_id,
        "effective_date": str(effective_date) if effective_date is not None else None,
        "relievers": tuple(_normalize_reliever(row) for row in relievers),
        "usage_missing": "relievers" not in team and "pitchers" not in team,
    }


def _normalize_reliever(reliever: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(reliever, Mapping):
        raise ValueError("each reliever usage row must be an object")
    appearances = max(0, _integer(reliever.get("appearances")))
    high_leverage = max(0, _integer(reliever.get("high_leverage_appearances")))
    recent = reliever.get("recent_appearances")
    recent_missing = recent is None
    if recent is None:
        recent = ()
    if not isinstance(recent, Sequence) or isinstance(recent, (str, bytes)):
        raise ValueError("recent_appearances must be a list")
    explicit_availability = reliever.get("availability_probability")
    return {
        "player_id": str(reliever.get("player_id", reliever.get("pitcher_id", "unknown"))),
        "role": _ROLE_ALIASES.get(_text(reliever.get("role")), _text(reliever.get("role"))),
        "appearances": appearances,
        "high_leverage_appearances": high_leverage,
        "save_opportunities": max(0, _integer(reliever.get("save_opportunities"))),
        "holds": max(0, _integer(reliever.get("holds"))),
        "average_entry_inning": _number(reliever.get("average_entry_inning"), 6.0),
        "inherited_runners": max(0, _integer(reliever.get("inherited_runners"))),
        "component_quality": _rate(reliever.get("component_quality"), 0.60),
        "availability_probability": (
            None
            if explicit_availability is None
            else _rate(explicit_availability, 0.0)
        ),
        "recent_appearances": tuple(_normalize_appearance(item) for item in recent),
        "recent_missing": recent_missing,
    }


def _normalize_appearance(appearance: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "days_ago": max(1, _integer(appearance.get("days_ago"), 1)),
        "pitches": max(0, _integer(appearance.get("pitches"))),
        "runs": max(0, _integer(appearance.get("runs"))),
        "leverage": _text(appearance.get("leverage")),
    }


def _classify_tier(reliever: Mapping[str, Any]) -> tuple[str, tuple[str, ...]]:
    role = _text(reliever.get("role"))
    appearances = max(0, _integer(reliever.get("appearances")))
    high_leverage = max(0, _integer(reliever.get("high_leverage_appearances")))
    high_rate = high_leverage / max(1, appearances)
    saves = max(0, _integer(reliever.get("save_opportunities")))
    holds = max(0, _integer(reliever.get("holds")))
    entry = _number(reliever.get("average_entry_inning"), 6.0)
    evidence: list[str] = []
    if appearances < 8:
        evidence.append("insufficient_sample")
    if role in {"closer", "fireman", "high_leverage"} or saves >= 10:
        evidence.append("closing_usage")
        return "A", tuple(evidence)
    if role == "trusted_bridge":
        evidence.append("bridge_usage")
        if holds:
            evidence.append("hold_usage")
        if reliever.get("inherited_runners", 0):
            evidence.append("inherited_runner_usage")
        return "B", tuple(evidence)
    if role in {"primary_setup", "setup"} or high_rate >= 0.55 or (entry >= 7.5 and holds >= 8):
        evidence.append("high_leverage_usage")
        if holds:
            evidence.append("hold_usage")
        return "A", tuple(evidence)
    if high_rate >= 0.28 or holds >= max(4, appearances // 5):
        evidence.append("bridge_usage")
        if reliever.get("inherited_runners", 0):
            evidence.append("inherited_runner_usage")
        return "B", tuple(evidence)
    if role in {"mop_up", "low_leverage"} or (appearances >= 8 and high_rate < 0.08 and entry < 6.0):
        evidence.append("low_leverage_usage")
        return "D", tuple(evidence)
    if role in {"middle", "long", "bulk", "conditional"} or appearances >= 8:
        evidence.append("middle_relief_usage")
        return "C", tuple(evidence)
    evidence.append("insufficient_sample")
    return "D", tuple(evidence)


def _assess_reliever(reliever: Mapping[str, Any], effective_date: str | None) -> RelieverAssessment:
    tier, evidence = _classify_tier(reliever)
    availability, uncertainty = _availability(reliever, tier)
    return RelieverAssessment(
        player_id=str(reliever["player_id"]),
        tier=tier,
        evidence=evidence,
        effective_date=effective_date,
        availability_probability=availability,
        uncertainty=uncertainty,
        component_quality=_rate(reliever.get("component_quality"), 0.60),
    )


def _availability(reliever: Mapping[str, Any], tier: str) -> tuple[float, float]:
    explicit = reliever.get("availability_probability")
    value = _TIER_BASE_AVAILABILITY[tier] if explicit is None else float(explicit)
    recent = tuple(reliever.get("recent_appearances", ()))
    days = {max(1, _integer(item.get("days_ago"), 1)) for item in recent}
    consecutive = 0
    expected_day = 1
    while expected_day in days:
        consecutive += 1
        expected_day += 1
    day_one = [item for item in recent if _integer(item.get("days_ago"), 1) == 1]
    day_two = [item for item in recent if _integer(item.get("days_ago"), 1) == 2]
    if consecutive >= 2:
        value -= {"A": 0.28, "B": 0.22, "C": 0.12, "D": 0.08}[tier]
    if day_one:
        pitches = max(_integer(item.get("pitches")) for item in day_one)
        if pitches >= 25:
            value -= {"A": 0.22, "B": 0.17, "C": 0.10, "D": 0.06}[tier]
        elif pitches >= 18:
            value -= {"A": 0.10, "B": 0.08, "C": 0.05, "D": 0.03}[tier]
    if day_two and not day_one:
        pitches = max(_integer(item.get("pitches")) for item in day_two)
        if pitches >= 30:
            value -= {"A": 0.09, "B": 0.10, "C": 0.06, "D": 0.03}[tier]
        elif pitches >= 20:
            value -= {"A": 0.04, "B": 0.05, "C": 0.03, "D": 0.02}[tier]
    if any(_integer(item.get("days_ago"), 1) in (2, 3) and _integer(item.get("pitches")) >= 30 for item in recent) and not day_one:
        value -= {"A": 0.04, "B": 0.06, "C": 0.04, "D": 0.02}[tier]
    if not recent:
        uncertainty = 0.16 if reliever.get("recent_missing") else 0.06
    else:
        uncertainty = 0.08 + 0.04 * min(3, consecutive) + 0.03 * (1.0 if day_one else 0.0)
    appearances = max(0, _integer(reliever.get("appearances")))
    uncertainty += 0.30 / math.sqrt(max(1, appearances))
    lower, upper = (0.05, 0.98) if explicit is None else (0.0, 1.0)
    return max(lower, min(upper, value)), min(0.60, uncertainty)


def _tier_availability(
    assessments: Mapping[str, RelieverAssessment], priors: Mapping[str, float]
) -> dict[str, float]:
    result = {tier: 0.0 for tier in BULLPEN_TIERS}
    counts = {tier: 0 for tier in BULLPEN_TIERS}
    for assessment in assessments.values():
        result[assessment.tier] += assessment.availability_probability
        counts[assessment.tier] += 1
    for tier in BULLPEN_TIERS:
        if counts[tier]:
            result[tier] /= counts[tier]
        else:
            result[tier] = max(0.05, min(0.95, 0.65 + 0.30 * priors.get(tier, 0.25)))
    return result


def _starter_exit_values(starter_exit: Mapping[str, Any] | None) -> dict[str, float]:
    values = starter_exit or {}
    before_5 = _rate(values.get("before_5"), 0.12)
    before_6 = _rate(values.get("before_6"), 0.28)
    before_7 = _rate(values.get("before_7"), 0.45)
    early = max(0.0, min(1.0, 0.50 * before_5 + 0.30 * before_6 + 0.20 * before_7))
    return {"before_5": before_5, "before_6": before_6, "before_7": before_7, "early_exit": early}


def _game_script_values(game_script: Mapping[str, Any] | None) -> dict[str, float]:
    values = game_script or {}
    margin = _number(values.get("expected_margin"), 0.0)
    blowout = _rate(values.get("blowout_probability"), 0.08 if abs(margin) < 4 else 0.65)
    close = _rate(values.get("close_probability"), max(0.0, 0.72 - 0.08 * abs(margin)))
    return {"close": close, "blowout": blowout, "margin": margin}


def _inning_mixture(
    availability: Mapping[str, float],
    exit_values: Mapping[str, float],
    script: Mapping[str, float],
) -> dict[int, dict[str, float]]:
    close_bases = {
        5: {"A": 0.04, "B": 0.42, "C": 0.32, "D": 0.06},
        6: {"A": 0.10, "B": 0.48, "C": 0.28, "D": 0.05},
        7: {"A": 0.28, "B": 0.48, "C": 0.20, "D": 0.04},
        8: {"A": 0.72, "B": 0.27, "C": 0.10, "D": 0.03},
        9: {"A": 0.82, "B": 0.14, "C": 0.05, "D": 0.02},
    }
    blowout_bases = {
        5: {"A": 0.03, "B": 0.30, "C": 0.48, "D": 0.14},
        6: {"A": 0.05, "B": 0.28, "C": 0.52, "D": 0.18},
        7: {"A": 0.16, "B": 0.20, "C": 0.48, "D": 0.38},
        8: {"A": 0.50, "B": 0.16, "C": 0.31, "D": 0.62},
        9: {"A": 0.50, "B": 0.10, "C": 0.23, "D": 0.68},
    }
    close_weight = script["close"]
    blowout_weight = script["blowout"]
    neutral_weight = max(0.0, 1.0 - close_weight - blowout_weight)
    result: dict[int, dict[str, float]] = {}
    for inning in range(5, 10):
        result[inning] = {}
        for tier in BULLPEN_TIERS:
            neutral = 0.55 * close_bases[inning][tier] + 0.45 * blowout_bases[inning][tier]
            raw = (
                close_weight * close_bases[inning][tier]
                + blowout_weight * blowout_bases[inning][tier]
                + neutral_weight * neutral
            )
            raw *= 0.55 + 0.45 * availability[tier]
            result[inning][tier] = max(0.0, min(1.0, raw))
        if inning == 5:
            result[inning]["B"] = min(1.0, result[inning]["B"] + 0.20 * exit_values["early_exit"])
            result[inning]["C"] = min(1.0, result[inning]["C"] + 0.15 * exit_values["early_exit"])
            result[inning]["D"] = min(1.0, result[inning]["D"] + 0.08 * exit_values["early_exit"])
        elif inning == 6:
            result[inning]["B"] = min(1.0, result[inning]["B"] + 0.12 * exit_values["early_exit"])
            result[inning]["C"] = min(1.0, result[inning]["C"] + 0.10 * exit_values["early_exit"])
    return result


def _quality(
    assessments: Mapping[str, RelieverAssessment], tiers: Sequence[str], weights: Sequence[float]
) -> float:
    numerator = denominator = 0.0
    for tier, weight in zip(tiers, weights):
        arms = [item for item in assessments.values() if item.tier == tier]
        availability = sum(item.availability_probability for item in arms) / max(1, len(arms))
        quality = sum(item.component_quality for item in arms) / max(1, len(arms))
        numerator += weight * availability * quality * _TIER_QUALITY_WEIGHT[tier]
        denominator += weight * _TIER_QUALITY_WEIGHT[tier]
    return max(0.0, min(1.0, numerator / max(0.01, denominator)))


def _team_penalty(assessments: Mapping[str, RelieverAssessment]) -> float:
    numerator = denominator = 0.0
    for assessment in assessments.values():
        weight = _TIER_PENALTY_WEIGHT[assessment.tier]
        numerator += weight * (1.0 - assessment.availability_probability)
        denominator += weight
    # Non-core workload remains visible in the report but has deliberately small weight.
    return max(0.0, min(1.0, 0.55 * numerator / max(0.01, denominator)))


def _low_leverage_exposure(
    mixture: Mapping[int, Mapping[str, float]],
    exit_values: Mapping[str, float],
    script: Mapping[str, float],
) -> float:
    late_low = sum(mixture[inning][tier] for inning in (7, 8, 9) for tier in ("C", "D")) / 3.0
    early_low = 0.12 * exit_values["early_exit"]
    blowout = 0.35 * script["blowout"]
    return max(0.0, min(1.0, 0.55 * late_low + early_low + blowout))


def _projection_uncertainty(
    assessments: Mapping[str, RelieverAssessment],
    prior: float,
    usage_missing: bool,
    starter_exit: Mapping[str, Any] | None,
    game_script: Mapping[str, Any] | None,
) -> float:
    mean = sum(item.uncertainty for item in assessments.values()) / max(1, len(assessments))
    uncertainty = prior + mean + (0.16 if usage_missing else 0.0)
    if starter_exit is None:
        uncertainty += 0.08
    if game_script is None:
        uncertainty += 0.06
    return min(1.0, uncertainty)


def _text(value: Any) -> str:
    return str(value or "").strip().lower().replace("-", "_").replace(" ", "_")


def _number(value: Any, default: float = 0.0) -> float:
    if value is None or value == "":
        return float(default)
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"bullpen numeric value is invalid: {value!r}") from exc
    return result if math.isfinite(result) else float(default)


def _integer(value: Any, default: int = 0) -> int:
    return int(_number(value, default))


def _rate(value: Any, default: float) -> float:
    return max(0.0, min(1.0, _number(value, default)))


__all__ = [
    "BULLPEN_TIERS",
    "BullpenModel",
    "BullpenProjection",
    "RelieverAssessment",
    "classify_reliever_tier",
    "fit_bullpen_model",
    "handoff_tier_mixture",
    "load_bullpen_usage",
    "normalize_reliever_role",
    "project_bullpen",
]
