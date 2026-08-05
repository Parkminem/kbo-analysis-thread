"""Deterministic game-script grading for immutable KBO V2 artifacts."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
import math
import re
from statistics import median
from typing import Any

from analysis_tools.model_v2.reference_stats import (
    ReferenceStatistics,
    TertileCutpoints,
    _validate_artifact as _validate_reference_artifact,
)
from analysis_tools.model_v2.schemas import (
    AuditArtifact,
    ComponentName,
    OfficialStatus,
    Phase,
    PostgameArtifact,
    PregameArtifact,
    PrimaryCause,
    ScriptGrade,
    Segment,
)
from analysis_tools.model_v2.sources import canonical_json_hash


MINIMUM_SCORABLE_COMPONENTS = 4
MINIMUM_ORIGINAL_WEIGHT = 70

DEFAULT_COMPONENT_WEIGHTS = {
    ComponentName.STARTER_SURVIVAL: 25,
    ComponentName.SCORING_ENVIRONMENT: 20,
    ComponentName.SIDE_MARGIN: 15,
    ComponentName.TRAFFIC_CREATION: 15,
    ComponentName.RUN_CONVERSION: 15,
    ComponentName.BULLPEN_TIMING_EFFECT: 10,
}

_CONFIG_WEIGHT_NAMES = {
    ComponentName.STARTER_SURVIVAL: "starter_survival",
    ComponentName.SCORING_ENVIRONMENT: "scoring_environment",
    ComponentName.SIDE_MARGIN: "side_margin",
    ComponentName.TRAFFIC_CREATION: "traffic_creation",
    ComponentName.RUN_CONVERSION: "run_conversion",
    ComponentName.BULLPEN_TIMING_EFFECT: "bullpen_timing_effect",
}


class InsufficientEvidence(ValueError):
    """The script score cannot be renormalized from the available claims."""


@dataclass(frozen=True)
class ComponentResult:
    """One rubric component before aggregate renormalization."""

    value: float | None
    weight: int
    evidence: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.value is not None and self.value not in (0.0, 0.5, 1.0):
            raise ValueError("component value must be 0, 0.5, 1, or unscorable")
        if type(self.weight) is not int or not 0 <= self.weight <= 100:
            raise ValueError("component weight must be an integer from 0 through 100")
        if not isinstance(self.evidence, Mapping):
            raise ValueError("component evidence must be a mapping")


@dataclass(frozen=True)
class FinalGrade:
    score: float
    grade: ScriptGrade
    exclusion_reason: str | None = None


def weighted_script_score(
    components: Mapping[Any, ComponentResult],
    *,
    minimum_components: int = MINIMUM_SCORABLE_COMPONENTS,
    minimum_original_weight: int = MINIMUM_ORIGINAL_WEIGHT,
) -> float:
    """Return the 0-100 score after evidence-qualified renormalization."""

    if not isinstance(components, Mapping):
        raise TypeError("components must be a mapping")
    if any(type(item) is not ComponentResult for item in components.values()):
        raise TypeError("components must contain ComponentResult values")
    minimum_components, minimum_original_weight = _validate_evidence_gates(
        minimum_components, minimum_original_weight
    )
    scorable = [item for item in components.values() if item.value is not None]
    original_weight = sum(item.weight for item in scorable)
    if original_weight == 0:
        raise InsufficientEvidence(
            "positive scorable original weight is required"
        )
    if (
        len(scorable) < minimum_components
        or original_weight < minimum_original_weight
    ):
        raise InsufficientEvidence(
            f"at least {minimum_components} components and "
            f"{minimum_original_weight} original weight are required"
        )
    earned = sum(item.weight * item.value for item in scorable)
    return round(100.0 * earned / original_weight, 2)


def assign_grade(
    score: float,
    *,
    primary_source_supported: bool,
    primary_inversion: bool,
    timing_inversion: bool,
    starter_inversion: bool,
    central_scenario_reversed: bool,
    side_supported: bool,
    scoring_supported: bool,
) -> ScriptGrade:
    """Apply the exact grade and inversion boundaries from the approved rubric."""

    score = _finite(score, "score")
    if not 0 <= score <= 100:
        raise ValueError("score must be from 0 through 100")
    if central_scenario_reversed and not side_supported and not scoring_supported:
        return ScriptGrade.C
    if score < 45:
        return ScriptGrade.C
    if score >= 75 and primary_source_supported and not (
        primary_inversion or timing_inversion or starter_inversion
    ):
        return ScriptGrade.A
    return ScriptGrade.B


def finalize_grade(
    components: Mapping[Any, ComponentResult],
    *,
    primary_source_supported: bool,
    primary_source_inverted: bool,
    starter_collapse_inverted: bool,
    minimum_components: int = MINIMUM_SCORABLE_COMPONENTS,
    minimum_original_weight: int = MINIMUM_ORIGINAL_WEIGHT,
    timing_inverted: bool = False,
    central_scenario_reversed: bool = False,
    side_supported: bool = True,
    scoring_supported: bool = True,
) -> FinalGrade:
    """Aggregate components and return an exclusion instead of a partial score."""

    try:
        score = weighted_script_score(
            components,
            minimum_components=minimum_components,
            minimum_original_weight=minimum_original_weight,
        )
    except InsufficientEvidence:
        return FinalGrade(0.0, ScriptGrade.EXCLUDED, "insufficient_evidence")
    return FinalGrade(
        score,
        assign_grade(
            score,
            primary_source_supported=primary_source_supported,
            primary_inversion=primary_source_inverted,
            timing_inversion=timing_inverted,
            starter_inversion=starter_collapse_inverted,
            central_scenario_reversed=central_scenario_reversed,
            side_supported=side_supported,
            scoring_supported=scoring_supported,
        ),
    )


def classify_tertile(value: float, cutpoints: TertileCutpoints) -> str:
    """Classify a value with frozen training-only lower/upper tertiles."""

    value = _finite(value, "tertile value")
    lower, upper = _cutpoint_values(cutpoints)
    if value < lower:
        return "low"
    if value < upper:
        return "neutral"
    return "high"


def interval_contains(actual: float, interval: Any) -> bool:
    """Return whether an integer outcome is inside inclusive interval endpoints."""

    actual = _finite(actual, "actual interval value")
    lower, upper = _interval_endpoints(interval)
    return lower <= actual <= upper


def margin_class(simulated_margins: Sequence[float]) -> str:
    """Classify a prediction from the median absolute simulated margin."""

    if not isinstance(simulated_margins, Sequence) or isinstance(
        simulated_margins, (str, bytes)
    ):
        raise TypeError("simulated margins must be a sequence")
    if not simulated_margins:
        raise ValueError("simulated margins cannot be empty")
    values = [abs(_finite(value, "simulated margin")) for value in simulated_margins]
    return "separation" if median(values) >= 3 else "close"


def observed_margin_class(home_runs: int, away_runs: int) -> str:
    """Classify an observed tie or 1-2 run game as close, otherwise separation."""

    home = _nonnegative_number(home_runs, "home runs")
    away = _nonnegative_number(away_runs, "away runs")
    return "separation" if abs(home - away) >= 3 else "close"


def baseruns_supports_class(
    base_runs: float,
    traffic: float,
    predicted_class: str,
    cutpoints: TertileCutpoints,
) -> bool:
    """Check BaseRuns conversion without replacing scoreboard conversion."""

    conversion = _nonnegative_number(base_runs, "BaseRuns") / max(
        _nonnegative_number(traffic, "traffic"), 1.0
    )
    return classify_tertile(conversion, cutpoints) == predicted_class


def bullpen_entry_matches(
    predicted_inning: int | None, observed_inning: int | None
) -> bool:
    """Match complete games exactly and entry innings within one inning."""

    if predicted_inning is None or observed_inning is None:
        return predicted_inning is None and observed_inning is None
    if type(predicted_inning) is not int or type(observed_inning) is not int:
        raise TypeError("bullpen entry innings must be integers or None")
    if predicted_inning < 1 or observed_inning < 1:
        raise ValueError("bullpen entry innings must be positive")
    return abs(predicted_inning - observed_inning) <= 1


def bullpen_effect_class(
    runs: float,
    innings: float,
    *,
    relief_runs_per_inning: float,
) -> str:
    """Classify relief performance against the frozen league neutral rate."""

    runs = _nonnegative_number(runs, "relief runs")
    innings = _nonnegative_number(innings, "relief innings")
    baseline = _nonnegative_number(
        relief_runs_per_inning, "relief runs per inning"
    ) * innings
    deviation = runs - baseline
    if deviation <= -0.5:
        return "suppresses"
    if deviation >= 0.5:
        return "adds"
    return "neutral"


def decisive_bullpen_effect(
    team_relief: Mapping[str, tuple[float, float]],
    *,
    relief_runs_per_inning: float,
) -> tuple[str, str]:
    """Return the decisive team/effect when absolute deviations differ by 0.50."""

    if not isinstance(team_relief, Mapping) or len(team_relief) != 2:
        raise ValueError("decisive bullpen effect requires exactly two teams")
    baseline_rate = _nonnegative_number(
        relief_runs_per_inning, "relief runs per inning"
    )
    deviations: dict[str, float] = {}
    effects: dict[str, str] = {}
    for team_id, values in team_relief.items():
        if type(team_id) is not str or not team_id:
            raise ValueError("bullpen team IDs must be nonempty strings")
        if not isinstance(values, (tuple, list)) or len(values) != 2:
            raise ValueError("team relief values must contain runs and innings")
        runs = _nonnegative_number(values[0], "relief runs")
        innings = _nonnegative_number(values[1], "relief innings")
        deviations[team_id] = runs - baseline_rate * innings
        effects[team_id] = bullpen_effect_class(
            runs, innings, relief_runs_per_inning=baseline_rate
        )
    ordered = sorted(deviations, key=lambda team: (-abs(deviations[team]), team))
    if abs(deviations[ordered[0]]) - abs(deviations[ordered[1]]) < 0.5:
        return ("balanced", "neutral")
    decisive = ordered[0]
    return decisive, effects[decisive]


def starter_collapse_inverted(
    predicted_vulnerable_team_id: str | None,
    starter_lines: Mapping[str, Any],
    *,
    home_team_id: str,
    away_team_id: str,
) -> bool:
    """Apply the exact starter-collapse inversion definition."""

    vulnerable = _normalize_team_id(
        predicted_vulnerable_team_id, home_team_id, away_team_id
    )
    if vulnerable is None:
        return False
    opponent = away_team_id if vulnerable == home_team_id else home_team_id
    if vulnerable not in starter_lines or opponent not in starter_lines:
        return False
    predicted_line = starter_lines[vulnerable]
    opposing_line = starter_lines[opponent]
    return (
        predicted_line.outs >= 15
        and predicted_line.runs <= 2
        and (opposing_line.outs < 15 or opposing_line.runs >= 4)
    )


def build_component_results(
    pregame: PregameArtifact,
    postgame: PostgameArtifact,
    reference_stats: ReferenceStatistics,
    config: Any | None = None,
) -> dict[ComponentName, ComponentResult]:
    """Build all six components from explicit predictions and postgame facts."""

    pregame, postgame = _coerce_artifacts(pregame, postgame)
    _validate_game_pair(pregame, postgame, reference_stats)
    weights = _component_weights(config)
    hard_postgame_reasons = tuple(
        reason
        for reason in postgame.exclusion_reasons
        if reason != "re24_incomplete"
    )
    if postgame.official_status != OfficialStatus.FINAL or hard_postgame_reasons:
        unavailable_reason = (
            "non_final_game"
            if postgame.official_status != OfficialStatus.FINAL
            else "postgame_excluded"
        )
        return {
            name: _unscorable(weight, unavailable_reason)
            for name, weight in weights.items()
        }

    claims = _audit_claims(pregame)
    if not _uses_explicit_claim_semantics(pregame.model_version):
        claims = _with_v2_structured_defaults(pregame, claims)

    return {
        ComponentName.STARTER_SURVIVAL: _score_starter(
            claims.get("starter_survival"), pregame, postgame, weights
        ),
        ComponentName.SCORING_ENVIRONMENT: _score_scoring_environment(
            claims.get("scoring_environment"), postgame, weights
        ),
        ComponentName.SIDE_MARGIN: _score_side_margin(
            claims.get("side_margin"), pregame, postgame, weights
        ),
        ComponentName.TRAFFIC_CREATION: _score_traffic(
            claims.get("traffic_creation"), pregame, postgame, reference_stats, weights
        ),
        ComponentName.RUN_CONVERSION: _score_conversion(
            claims.get("run_conversion"), pregame, postgame, reference_stats, weights
        ),
        ComponentName.BULLPEN_TIMING_EFFECT: _score_bullpen(
            claims.get("bullpen_timing_effect"),
            pregame,
            postgame,
            reference_stats,
            weights,
        ),
    }


def grade_game(
    pregame: PregameArtifact,
    postgame: PostgameArtifact,
    reference_stats: ReferenceStatistics,
    config: Any,
) -> AuditArtifact:
    """Grade one immutable pregame/postgame pair into an AuditArtifact."""

    pregame, postgame = _coerce_artifacts(pregame, postgame)
    _validate_game_pair(pregame, postgame, reference_stats)
    minimum_components, minimum_original_weight = _evidence_gates(config)
    revisions = {
        "pregame_revision": canonical_json_hash(pregame.model_dump(mode="json")),
        "postgame_revision": canonical_json_hash(postgame.model_dump(mode="json")),
        "reference_stats_revision": reference_stats.content_hash,
    }
    pregame_exclusion_reasons = _pregame_eligibility_reasons(pregame)
    if pregame_exclusion_reasons:
        components = {
            name: _unscorable(weight, "ineligible_pregame")
            for name, weight in _component_weights(config).items()
        }
        evidence = _audit_evidence(
            components,
            score=0.0,
            primary_source_supported=False,
            primary_source_inverted=False,
            starter_collapse_inverted=False,
            projected_survivor_inverted=False,
            timing_inverted=False,
            central_scenario_reversed=False,
            side_supported=False,
            scoring_environment_supported=False,
            minimum_components=minimum_components,
            minimum_original_weight=minimum_original_weight,
            additional_ineligibility_reasons=pregame_exclusion_reasons,
        )
        return AuditArtifact.model_validate(
            {
                "schema_version": "2.0",
                "game_id": pregame.game_id,
                **revisions,
                "component_scores": _artifact_components(components),
                "script_score": 0.0,
                "script_grade": ScriptGrade.EXCLUDED,
                "primary_cause": None,
                "secondary_tags": [],
                "market_results": [],
                "evidence": evidence,
                "exclusion_reasons": pregame_exclusion_reasons,
            }
        )
    hard_postgame_reasons = tuple(
        reason
        for reason in postgame.exclusion_reasons
        if reason != "re24_incomplete"
    )
    components = build_component_results(pregame, postgame, reference_stats, config)
    component_scores = _artifact_components(components)
    market_results = (
        ()
        if postgame.official_status != OfficialStatus.FINAL
        or hard_postgame_reasons
        else _market_results(pregame, postgame)
    )
    if postgame.official_status != OfficialStatus.FINAL or hard_postgame_reasons:
        reasons = (
            hard_postgame_reasons
            or tuple(postgame.exclusion_reasons)
            or ("non_final",)
        )
        evidence = _audit_evidence(
            components,
            score=0.0,
            primary_source_supported=False,
            primary_source_inverted=False,
            starter_collapse_inverted=False,
            projected_survivor_inverted=False,
            timing_inverted=False,
            central_scenario_reversed=False,
            side_supported=False,
            scoring_environment_supported=False,
            minimum_components=minimum_components,
            minimum_original_weight=minimum_original_weight,
            additional_ineligibility_reasons=reasons,
        )
        return AuditArtifact.model_validate(
            {
                "schema_version": "2.0",
                "game_id": pregame.game_id,
                **revisions,
                "component_scores": component_scores,
                "script_score": 0.0,
                "script_grade": ScriptGrade.EXCLUDED,
                "primary_cause": None,
                "secondary_tags": [],
                "market_results": market_results,
                "evidence": evidence,
                "exclusion_reasons": reasons,
            }
        )

    claims = _audit_claims(pregame)
    starter_inversion = _starter_inversion_from_claims(claims, pregame, postgame)
    projected_survivor_inversion = (
        components[ComponentName.STARTER_SURVIVAL].evidence.get(
            "projected_survivor_inverted"
        )
        is True
    )
    starter_grade_inversion = starter_inversion or projected_survivor_inversion
    primary_supported = _primary_source_supported(claims, pregame, postgame)
    primary_inversion = _primary_source_inversion(claims, pregame, postgame)
    timing_inversion = _timing_inversion(claims, pregame, postgame)
    side_supported = _component_supported(components[ComponentName.SIDE_MARGIN])
    scoring_supported = _component_supported(
        components[ComponentName.SCORING_ENVIRONMENT]
    )
    central_reversal = _central_scenario_reversed(
        claims,
        starter_inversion=starter_grade_inversion,
        primary_inversion=primary_inversion,
    )
    final = finalize_grade(
        components,
        primary_source_supported=primary_supported,
        primary_source_inverted=primary_inversion,
        starter_collapse_inverted=starter_grade_inversion,
        minimum_components=minimum_components,
        minimum_original_weight=minimum_original_weight,
        timing_inverted=timing_inversion,
        central_scenario_reversed=central_reversal,
        side_supported=side_supported,
        scoring_supported=scoring_supported,
    )
    tags = list(
        _sequencing_tags(claims, components, pregame, postgame, reference_stats)
    )
    if starter_grade_inversion:
        tags.append("starter_collapse_inversion")
    if primary_inversion:
        tags.append("primary_source_inversion")
    if timing_inversion:
        tags.append("timing_inversion")
    tags.extend(_external_variance_tags(postgame, config))
    tags = list(dict.fromkeys(tags))
    evidence = _audit_evidence(
        components,
        score=final.score,
        primary_source_supported=primary_supported,
        primary_source_inverted=primary_inversion,
        starter_collapse_inverted=starter_inversion,
        projected_survivor_inverted=projected_survivor_inversion,
        timing_inverted=timing_inversion,
        central_scenario_reversed=central_reversal,
        side_supported=side_supported,
        scoring_environment_supported=scoring_supported,
        minimum_components=minimum_components,
        minimum_original_weight=minimum_original_weight,
    )

    excluded = final.grade == ScriptGrade.EXCLUDED
    return AuditArtifact.model_validate(
        {
            "schema_version": "2.0",
            "game_id": pregame.game_id,
            **revisions,
            "component_scores": component_scores,
            "script_score": final.score,
            "script_grade": final.grade,
            "primary_cause": (
                None
                if excluded
                else _primary_cause(
                    components,
                    claims,
                    starter_inversion=starter_inversion,
                    projected_survivor_inversion=projected_survivor_inversion,
                    primary_inversion=primary_inversion,
                    timing_inversion=timing_inversion,
                    primary_source_supported=primary_supported,
                    tags=tags,
                )
            ),
            "secondary_tags": tags,
            "market_results": market_results,
            "evidence": evidence,
            "exclusion_reasons": (
                (final.exclusion_reason,) if final.exclusion_reason else ()
            ),
        }
    )


def _score_starter(claim: Any, pregame, postgame, weights) -> ComponentResult:
    name = ComponentName.STARTER_SURVIVAL
    weight = weights[name]
    if not isinstance(claim, Mapping):
        return _unscorable(weight, "missing_explicit_claim")
    lines = {line.team_id: line for line in postgame.starter_lines}
    home_id, away_id = pregame.home_team.team_id, pregame.away_team.team_id
    vulnerable = _normalize_team_id(
        claim.get("vulnerable_team_id"), home_id, away_id
    )
    if "vulnerable_team_id" in claim and vulnerable is None:
        return _malformed_claim(weight, "starter")
    for side in ("home", "away"):
        if side not in claim:
            continue
        projection = claim[side]
        if not isinstance(projection, Mapping):
            return _malformed_claim(weight, "starter")
        has_outs = "expected_outs" in projection
        has_runs = "expected_runs" in projection
        if has_outs != has_runs:
            return _malformed_claim(weight, "starter")
        if has_outs:
            try:
                _nonnegative_number(projection["expected_outs"], "expected outs")
                _nonnegative_number(projection["expected_runs"], "expected runs")
            except (TypeError, ValueError):
                return _malformed_claim(weight, "starter")
    inverted = starter_collapse_inverted(
        vulnerable,
        lines,
        home_team_id=home_id,
        away_team_id=away_id,
    )
    general_risk_supported = False
    if vulnerable is not None:
        opponent = away_id if vulnerable == home_id else home_id
        general_risk_supported = _starter_general_risk_supported(
            lines[vulnerable], lines[opponent]
        )
    projected_survivor_inverted = _projected_survivor_inverted(
        claim,
        lines,
        home_team_id=home_id,
        away_team_id=away_id,
    )
    projections = []
    projection_evidence = {}
    for side, team_id in (("home", home_id), ("away", away_id)):
        predicted = claim.get(side)
        if not isinstance(predicted, Mapping):
            continue
        if "expected_outs" not in predicted or "expected_runs" not in predicted:
            continue
        line = lines.get(team_id)
        if line is None:
            continue
        outs_error = abs(_finite(predicted["expected_outs"], "expected outs") - line.outs)
        runs_error = abs(_finite(predicted["expected_runs"], "expected runs") - line.runs)
        matched = outs_error <= 3 and runs_error <= 2
        projections.append(matched)
        projection_evidence[side] = {
            "actual_outs": line.outs,
            "actual_runs": line.runs,
            "outs_error": outs_error,
            "runs_error": runs_error,
        }
    if inverted or projected_survivor_inverted:
        value = 0.0
    elif len(projections) == 2:
        value = (
            1.0
            if all(projections)
            else 0.5
            if any(projections)
            or general_risk_supported
            else 0.0
        )
    elif len(projections) == 1:
        value = (
            0.5
            if projections[0]
            or general_risk_supported
            else 0.0
        )
    elif vulnerable is not None:
        value = 0.5 if general_risk_supported else 0.0
    else:
        return _unscorable(weight, "missing_numeric_or_vulnerability_claim")
    return ComponentResult(
        value,
        weight,
        {
            "scorable": True,
            "vulnerable_team_id": vulnerable,
            "starter_collapse_inverted": inverted,
            "projected_survivor_inverted": projected_survivor_inverted,
            "general_risk_supported": general_risk_supported,
            "projections": projection_evidence,
        },
    )


def _score_scoring_environment(claim, postgame, weights) -> ComponentResult:
    weight = weights[ComponentName.SCORING_ENVIRONMENT]
    if not isinstance(claim, Mapping):
        return _unscorable(weight, "missing_explicit_claim")
    actuals = {
        "first_five": postgame.first_five_score.home
        + postgame.first_five_score.away,
        "full_game": postgame.final_score.home + postgame.final_score.away,
    }
    outcomes = {}
    for segment in ("first_five", "full_game"):
        if segment not in claim:
            continue
        segment_claim = claim[segment]
        if not isinstance(segment_claim, Mapping):
            return _unscorable(weight, "malformed_explicit_scoring_claim")
        try:
            outcomes[segment] = _segment_outcome(segment_claim, actuals[segment])
        except (TypeError, ValueError):
            return _unscorable(weight, "malformed_explicit_scoring_claim")
    if not outcomes:
        return _unscorable(weight, "missing_interval_or_direction_claim")
    matches = sum(outcome[0] for outcome in outcomes.values())
    full_game_miss = outcomes.get("full_game")
    both_threshold_directions_wrong = (
        len(outcomes) == 2
        and matches == 0
        and all(
            "interval" not in claim[segment]
            and claim[segment].get("direction") in ("over", "under")
            and claim[segment].get("threshold") is not None
            for segment in outcomes
        )
    )
    if both_threshold_directions_wrong:
        value = 0.0
    elif (
        full_game_miss is not None
        and not full_game_miss[0]
        and full_game_miss[1] >= 2
    ):
        value = 0.0
    elif len(outcomes) == 2 and matches == 2:
        value = 1.0
    elif matches >= 1:
        value = 0.5
    elif "full_game" in outcomes and outcomes["full_game"][1] <= 1:
        value = 0.5
    else:
        value = 0.0
    return ComponentResult(
        value,
        weight,
        {
            "scorable": True,
            "actual_totals": actuals,
            "segment_matches": {
                key: {"matched": matched, "miss_distance": distance}
                for key, (matched, distance) in outcomes.items()
            },
        },
    )


def _score_side_margin(claim, pregame, postgame, weights) -> ComponentResult:
    weight = weights[ComponentName.SIDE_MARGIN]
    if not isinstance(claim, Mapping):
        return _unscorable(weight, "missing_explicit_claim")
    home_id, away_id = pregame.home_team.team_id, pregame.away_team.team_id
    has_winner = "winner" in claim
    if has_winner:
        try:
            predicted_winner = _winner_value(claim["winner"], home_id, away_id)
        except (TypeError, ValueError):
            return _malformed_claim(weight, "side_margin")
    else:
        predicted_winner = None
    if "margin_class" in claim and claim["margin_class"] not in (
        "close",
        "separation",
    ):
        return _malformed_claim(weight, "side_margin")
    if "cover" in claim and claim["cover"] not in (1.5, "+1.5", "plus_1_5"):
        return _malformed_claim(weight, "side_margin")
    cover_team = _legacy_underdog_cover_team(claim, home_id, away_id)
    if "cover" in claim and cover_team is None:
        return _malformed_claim(weight, "side_margin")
    if not has_winner and cover_team is None:
        return _unscorable(weight, "missing_explicit_claim")
    actual_winner = _observed_winner(
        postgame.final_score.home, postgame.final_score.away, home_id, away_id
    )
    winner_match = predicted_winner == actual_winner if has_winner else None
    cover_match = None
    if cover_team is not None:
        selected_runs = (
            postgame.final_score.home
            if cover_team == home_id
            else postgame.final_score.away
        )
        opponent_runs = (
            postgame.final_score.away
            if cover_team == home_id
            else postgame.final_score.home
        )
        cover_match = selected_runs + 1.5 > opponent_runs
    predicted_margin = claim.get("margin_class")
    if not has_winner:
        value = 0.5 if cover_match else 0.0
        margin_match = None
    elif predicted_margin is None:
        value = 0.5 if winner_match else 0.0
        margin_match = None
    else:
        actual_margin = observed_margin_class(
            postgame.final_score.home, postgame.final_score.away
        )
        margin_match = predicted_margin == actual_margin
        value = 1.0 if winner_match and margin_match else 0.5 if winner_match else 0.0
    if cover_match:
        value = max(value, 0.5)
    return ComponentResult(
        value,
        weight,
        {
            "scorable": True,
            "predicted_winner": predicted_winner,
            "actual_winner": actual_winner,
            "winner_match": winner_match,
            "margin_match": margin_match,
            "cover_team_id": cover_team,
            "cover_match": cover_match,
        },
    )


def _score_traffic(claim, pregame, postgame, reference, weights) -> ComponentResult:
    weight = weights[ComponentName.TRAFFIC_CREATION]
    if not isinstance(claim, Mapping):
        return _unscorable(weight, "missing_explicit_claim")
    team_lines = {line.team_id: line for line in postgame.team_lines}
    sides = (("home", pregame.home_team.team_id), ("away", pregame.away_team.team_id))
    predicted_values: dict[str, float] = {}
    predicted_classes: dict[str, str] = {}
    actual_values: dict[str, float] = {}
    actual_classes: dict[str, str] = {}
    for side, team_id in sides:
        expected_key = f"{side}_expected"
        class_key = f"{side}_class"
        if expected_key in claim:
            try:
                predicted_values[side] = _nonnegative_number(
                    claim[expected_key], f"{side} expected traffic"
                )
            except (TypeError, ValueError):
                return _malformed_claim(weight, "traffic")
            predicted_classes[side] = classify_tertile(
                predicted_values[side], reference.traffic_cutpoints
            )
        elif class_key in claim:
            try:
                predicted_classes[side] = _traffic_class(claim[class_key])
            except (TypeError, ValueError):
                return _malformed_claim(weight, "traffic")
        line = team_lines[team_id]
        actual_values[side] = line.hits + line.walks + line.hit_by_pitch
        actual_classes[side] = classify_tertile(
            actual_values[side], reference.traffic_cutpoints
        )
    predicted_order = claim.get("ordering")
    if predicted_order is not None and predicted_order not in ("home", "away", "tie"):
        return _malformed_claim(weight, "traffic")
    if not predicted_classes and predicted_order is None:
        return _unscorable(weight, "missing_team_or_ordering_claim")
    class_matches = {
        side: predicted_classes[side] == actual_classes[side]
        for side in predicted_classes
    }
    if predicted_order is None and len(predicted_values) == 2:
        predicted_order = _ordering(
            predicted_values["home"], predicted_values["away"]
        )
    elif (
        predicted_order is None
        and not predicted_values
        and len(predicted_classes) == 2
    ):
        predicted_order = _ordering(
            _class_rank(predicted_classes["home"]),
            _class_rank(predicted_classes["away"]),
        )
    actual_order = _ordering(actual_values["home"], actual_values["away"])
    ordering_match = (
        predicted_order == actual_order if predicted_order is not None else None
    )
    if (
        len(predicted_classes) == 2
        and all(class_matches.values())
        and ordering_match
    ):
        value = 1.0
    elif any(class_matches.values()) or ordering_match is True:
        value = 0.5
    else:
        value = 0.0
    return ComponentResult(
        value,
        weight,
        {
            "scorable": True,
            "predicted_classes": predicted_classes,
            "actual_classes": actual_classes,
            "actual_traffic": actual_values,
            "predicted_ordering": predicted_order,
            "ordering_match": ordering_match,
        },
    )


def _score_conversion(claim, pregame, postgame, reference, weights) -> ComponentResult:
    weight = weights[ComponentName.RUN_CONVERSION]
    if not isinstance(claim, Mapping):
        return _unscorable(weight, "missing_explicit_claim")
    team_lines = {line.team_id: line for line in postgame.team_lines}
    base_runs = {metric.team_id: metric.value for metric in postgame.base_runs}
    side_ids = {"home": pregame.home_team.team_id, "away": pregame.away_team.team_id}
    predicted_runs: dict[str, float] = {}
    predicted_classes: dict[str, str] = {}
    actual_runs: dict[str, float] = {}
    actual_classes: dict[str, str] = {}
    base_classes: dict[str, str] = {}
    for side, team_id in side_ids.items():
        class_key = f"{side}_class"
        runs_key = f"{side}_expected_runs"
        traffic_key = f"{side}_expected_traffic"
        has_runs = runs_key in claim
        has_traffic = traffic_key in claim
        if has_runs != has_traffic:
            return _malformed_claim(weight, "conversion")
        if has_runs:
            try:
                runs = _nonnegative_number(claim[runs_key], runs_key)
                traffic = _nonnegative_number(claim[traffic_key], traffic_key)
            except (TypeError, ValueError):
                return _malformed_claim(weight, "conversion")
            predicted_runs[side] = runs
            predicted_classes[side] = classify_tertile(
                runs / max(traffic, 1), reference.scoreboard_conversion_cutpoints
            )
        elif class_key in claim:
            try:
                predicted_classes[side] = _traffic_class(claim[class_key])
            except (TypeError, ValueError):
                return _malformed_claim(weight, "conversion")
        line = team_lines[team_id]
        traffic = line.hits + line.walks + line.hit_by_pitch
        actual_runs[side] = line.runs
        actual_classes[side] = classify_tertile(
            line.runs / max(traffic, 1), reference.scoreboard_conversion_cutpoints
        )
        if team_id in base_runs:
            base_classes[side] = classify_tertile(
                base_runs[team_id] / max(traffic, 1),
                reference.scoreboard_conversion_cutpoints,
            )
    predicted_damage = None
    if "primary_damage" in claim and claim["primary_damage"] not in (
        "home",
        "away",
        "balanced",
    ):
        return _malformed_claim(weight, "conversion")
    if "primary_damage" in claim or len(predicted_runs) == 2:
        predicted_damage = _damage_label(
            predicted_runs.get("home"), predicted_runs.get("away"), claim
        )
    if not predicted_classes and predicted_damage is None:
        return _unscorable(weight, "missing_team_or_primary_damage_claim")
    actual_damage = _damage_label(actual_runs["home"], actual_runs["away"], {})
    damage_match = (
        predicted_damage == actual_damage if predicted_damage is not None else None
    )
    scoreboard_matches = {
        side: predicted_classes[side] == actual_classes[side]
        for side in predicted_classes
    }
    base_support = {
        side: side in base_classes
        and base_classes[side] == predicted_classes[side]
        and not scoreboard_matches[side]
        for side in predicted_classes
    }
    if (
        damage_match
        and len(predicted_classes) == 2
        and all(scoreboard_matches.values())
    ):
        value = 1.0
    elif (
        damage_match is True
        or any(scoreboard_matches.values())
        or any(base_support.values())
    ):
        value = 0.5
    else:
        value = 0.0
    return ComponentResult(
        value,
        weight,
        {
            "scorable": True,
            "predicted_classes": predicted_classes,
            "scoreboard_classes": actual_classes,
            "base_runs_classes": base_classes,
            "base_runs_support": base_support,
            "predicted_damage": predicted_damage,
            "actual_damage": actual_damage,
        },
    )


def _score_bullpen(claim, pregame, postgame, reference, weights) -> ComponentResult:
    weight = weights[ComponentName.BULLPEN_TIMING_EFFECT]
    if not isinstance(claim, Mapping):
        return _unscorable(weight, "missing_explicit_claim")
    side_ids = {"home": pregame.home_team.team_id, "away": pregame.away_team.team_id}
    observed_entries = _observed_bullpen_entries(postgame, side_ids.values())
    predicted_entries: dict[str, int | str | None] = {}
    entry_matches: dict[str, bool] = {}
    for side, team_id in side_ids.items():
        key = f"{side}_entry_inning"
        if key in claim:
            try:
                predicted_entries[side] = _bullpen_timing_value(claim[key])
            except (TypeError, ValueError):
                return _malformed_claim(weight, "bullpen")
            entry_matches[side] = _bullpen_timing_matches(
                predicted_entries[side], observed_entries[team_id]
            )
    legacy_timing_present = "timing" in claim or "entry_timing" in claim
    legacy_timing = claim.get("timing", claim.get("entry_timing"))
    legacy_timing_team = None
    if legacy_timing_present:
        legacy_timing_team = _legacy_claim_team(
            claim, side_ids, keys=("timing_team_id", "team_id", "side")
        )
        if legacy_timing_team is None:
            return _malformed_claim(weight, "bullpen")
        side = "home" if legacy_timing_team == side_ids["home"] else "away"
        if side not in predicted_entries:
            try:
                predicted_entries[side] = _bullpen_timing_value(legacy_timing)
            except (TypeError, ValueError):
                return _malformed_claim(weight, "bullpen")
            entry_matches[side] = _bullpen_timing_matches(
                predicted_entries[side], observed_entries[legacy_timing_team]
            )
    timing_available = bool(entry_matches)
    full_timing_vector = set(entry_matches) == {"home", "away"}
    timing_correct = timing_available and all(entry_matches.values())

    effect_keys = {
        f"{side}_{suffix}"
        for side in ("home", "away")
        for suffix in ("relief_runs", "relief_innings")
    }
    present_effect_keys = effect_keys.intersection(claim)
    if present_effect_keys and present_effect_keys != effect_keys:
        return _malformed_claim(weight, "bullpen")
    numeric_effect_available = effect_keys.issubset(claim)
    predicted_effect = None
    observed_effect = None
    effect_correct = False
    if numeric_effect_available:
        try:
            predicted_relief = {
                team_id: (
                    _nonnegative_number(
                        claim[f"{side}_relief_runs"], "relief runs"
                    ),
                    _nonnegative_number(
                        claim[f"{side}_relief_innings"], "relief innings"
                    ),
                )
                for side, team_id in side_ids.items()
            }
        except (TypeError, ValueError):
            return _malformed_claim(weight, "bullpen")
        predicted_effect = decisive_bullpen_effect(
            predicted_relief,
            relief_runs_per_inning=reference.league_relief_runs_per_inning,
        )
    else:
        predicted_effect = _legacy_bullpen_effect(claim, side_ids)
        if any(
            key in claim
            for key in ("effect", "effect_direction", "direction")
        ) and predicted_effect is None:
            return _malformed_claim(weight, "bullpen")
    effect_claimed = predicted_effect is not None
    effect_available = False
    if effect_claimed:
        observed_relief = _observed_relief(postgame, side_ids.values())
        if all(value is not None for value in observed_relief.values()):
            observed_effect = decisive_bullpen_effect(
                observed_relief,
                relief_runs_per_inning=reference.league_relief_runs_per_inning,
            )
            effect_available = True
            effect_correct = predicted_effect == observed_effect
    if not timing_available and not effect_available:
        if effect_claimed:
            return _unscorable(weight, "missing_exact_relief_outs")
        return _unscorable(weight, "missing_explicit_timing_or_effect_claim")
    full_match = full_timing_vector and timing_correct and effect_correct
    effect_inverted = effect_available and not effect_correct
    value = (
        0.0
        if effect_inverted
        else 1.0
        if full_match
        else 0.5
        if timing_correct or effect_correct
        else 0.0
    )
    return ComponentResult(
        value,
        weight,
        {
            "scorable": True,
            "predicted_entries": predicted_entries,
            "observed_entries": {
                side: observed_entries[team_id] for side, team_id in side_ids.items()
            },
            "entry_matches": entry_matches,
            "full_timing_vector": full_timing_vector,
            "predicted_decisive_effect": predicted_effect,
            "observed_decisive_effect": observed_effect,
            "decisive_effect_inverted": effect_inverted,
        },
    )


def _market_results(pregame, postgame) -> tuple[dict[str, Any], ...]:
    if postgame.official_status != OfficialStatus.FINAL:
        return ()
    thresholds = pregame.market_thresholds
    home_id, away_id = pregame.home_team.team_id, pregame.away_team.team_id
    final_home, final_away = postgame.final_score.home, postgame.final_score.away
    first_home, first_away = postgame.first_five_score.home, postgame.first_five_score.away
    source_model = pregame.features.get("selection_source_model")
    source_evidence = (
        {"source_model": source_model}
        if source_model in {"V1", "V2"}
        else {}
    )
    grouped: dict[str, dict[tuple[Any, ...], Any]] = {}
    for selection in pregame.market_selections:
        if selection.kind == "handicap" and Decimal(str(selection.value)) not in (
            Decimal("-1.5"),
            Decimal("1.5"),
        ):
            continue
        team_id = _normalize_team_id(selection.team_id, home_id, away_id)
        value_key = (
            None
            if selection.value is None
            else Decimal(str(selection.value))
        )
        identity = (selection.kind, value_key, selection.direction, team_id)
        grouped.setdefault(selection.kind, {}).setdefault(identity, selection)

    results = []
    for kind, unique_selections in grouped.items():
        available_threshold = _available_market_threshold(kind, thresholds)
        if len(unique_selections) > 1:
            if kind != "winner" and available_threshold is None:
                continue
            results.append(
                {
                    "market_id": f"{kind.replace('_', '-')}-unscorable",
                    "threshold": available_threshold,
                    "result": "UNSCORABLE",
                    "evidence": {
                        "kind": kind,
                        "reason": "conflicting_duplicate_selections",
                        "selection_count": len(unique_selections),
                    },
                }
            )
            continue

        selection = next(iter(unique_selections.values()))
        kind = selection.kind
        direction = selection.direction
        team_id = _normalize_team_id(selection.team_id, home_id, away_id)
        if kind == "winner":
            actual_winner = _observed_winner(
                final_home, final_away, home_id, away_id
            )
            result = (
                "PUSH"
                if actual_winner == "tie"
                else "WIN"
                if team_id == actual_winner
                else "LOSS"
            )
            results.append(
                {
                    "market_id": f"winner-{team_id}",
                    "threshold": None,
                    "result": result,
                    "evidence": {
                        "kind": kind,
                        "selected_team_id": team_id,
                        "actual_winner": actual_winner,
                        **source_evidence,
                    },
                }
            )
            continue

        value = _finite(selection.value, "selection value")
        if (
            available_threshold is None
            or not _selection_matches_threshold(kind, value, available_threshold)
        ):
            continue
        value = available_threshold
        if kind == "handicap":
            threshold_team = _normalize_team_id(
                thresholds.full_game_handicap_team_id, home_id, away_id
            )
            if threshold_team is None or threshold_team != team_id:
                continue
        result = None
        evidence: dict[str, Any] = {
            "kind": kind,
            "available_threshold": available_threshold,
            **source_evidence,
        }
        if kind in ("full_total", "first_five_total"):
            total = final_home + final_away if kind == "full_total" else first_home + first_away
            result = _total_result(total, value, direction)
            market_id = f"{kind.replace('_', '-')}-{direction}"
            evidence.update({"direction": direction, "actual_total": total})
        elif kind == "handicap" and team_id is not None and abs(value) == 1.5:
            selected_runs = final_home if team_id == home_id else final_away
            opponent_runs = final_away if team_id == home_id else final_home
            adjusted = selected_runs - opponent_runs + value
            result = "WIN" if adjusted > 0 else "LOSS" if adjusted < 0 else "PUSH"
            market_id = f"handicap-{team_id}"
            evidence.update({"selected_team_id": team_id, "adjusted_margin": adjusted})
        else:
            continue
        results.append(
            {
                "market_id": market_id,
                "threshold": value,
                "result": result,
                "evidence": evidence,
            }
        )
    return tuple(results)


def _available_market_threshold(kind, thresholds) -> float | None:
    if thresholds is None:
        return None
    field_name = {
        "full_total": "full_game_total",
        "first_five_total": "first_five_total",
        "handicap": "full_game_handicap",
    }.get(kind)
    if field_name is None:
        return None
    value = getattr(thresholds, field_name)
    return None if value is None else _finite(value, f"{field_name} threshold")


def _selection_matches_threshold(kind, selection, available) -> bool:
    selection_value = Decimal(str(selection))
    available_value = Decimal(str(available))
    if kind == "handicap":
        return (
            selection_value in (Decimal("-1.5"), Decimal("1.5"))
            and available_value == selection_value
        )
    return selection_value == available_value


def _sequencing_tags(claims, components, pregame, postgame, reference) -> tuple[str, ...]:
    traffic = components[ComponentName.TRAFFIC_CREATION]
    if traffic.value is None or traffic.value < 0.5:
        return ()
    scoring_result = components[ComponentName.SCORING_ENVIRONMENT]
    if scoring_result.value is None:
        return ()
    scoring = claims.get("scoring_environment")
    if not isinstance(scoring, Mapping) or not isinstance(
        scoring.get("full_game"), Mapping
    ):
        return ()
    actual_total = postgame.final_score.home + postgame.final_score.away
    full_claim = scoring["full_game"]
    if (
        full_claim.get("direction") != "over"
        or full_claim.get("threshold") is None
    ):
        return ()
    threshold = _finite(full_claim["threshold"], "scoring threshold")
    if actual_total > threshold:
        return ()
    base_total = sum(metric.value for metric in postgame.base_runs)
    base_support = (
        len(postgame.base_runs) == 2
        and _base_runs_support_scoring_path(base_total, actual_total, full_claim)
    )
    re24_support = (
        postgame.re24 is not None
        and len(postgame.re24) == 2
        and actual_total - sum(metric.value for metric in postgame.re24) > threshold
    )
    if not base_support and not re24_support:
        return ()
    return ("traffic_model_supported", "sequencing_conversion_loss")


def _external_variance_tags(postgame, config) -> tuple[str, ...]:
    audit_config = getattr(config, "audit", config)
    thresholds = getattr(audit_config, "external_variance_thresholds", None)
    if thresholds is None:
        return ()
    game_errors = sum(line.errors for line in postgame.team_lines)
    unusual_reliever_event = any(
        line.runs > thresholds.reliever_runs
        or line.inherited_runners > thresholds.reliever_inherited_runners
        for line in postgame.reliever_lines
    )
    if game_errors > thresholds.game_errors or unusual_reliever_event:
        return ("external_variance",)
    return ()


def _base_runs_support_scoring_path(base_total, actual_total, claim) -> bool:
    direction = claim.get("direction")
    threshold = claim.get("threshold")
    if direction != "over" or threshold is None:
        return False
    threshold = _finite(threshold, "scoring threshold")
    return actual_total <= threshold < base_total


def _primary_source_supported(claims, pregame, postgame) -> bool:
    source = claims.get("primary_scoring_source")
    if not isinstance(source, Mapping):
        return False
    home_id, away_id = pregame.home_team.team_id, pregame.away_team.team_id
    has_team = "team_id" in source
    predicted_team = _normalize_team_id(source.get("team_id"), home_id, away_id)
    if has_team and predicted_team is None:
        return False
    segment = source.get("segment")
    if segment not in (None, "offense", "starter", "bullpen"):
        return False
    if predicted_team is not None and _opposite_team_dominates(
        predicted_team, postgame, home_id, away_id
    ):
        return False
    if segment in ("starter", "bullpen"):
        if predicted_team is None:
            return False
        defensive_team = _opponent_team_id(predicted_team, home_id, away_id)
        starter_runs, bullpen_runs = _pitching_source_runs(
            postgame, defensive_team
        )
        observed_segment = (
            "starter"
            if starter_runs > bullpen_runs
            else "bullpen"
            if bullpen_runs > starter_runs
            else "balanced"
        )
        return segment == observed_segment
    elif segment == "offense" and not has_team:
        return False
    if not has_team:
        return False
    return predicted_team == _observed_winner(
        postgame.final_score.home,
        postgame.final_score.away,
        home_id,
        away_id,
    )


def _primary_source_inversion(claims, pregame, postgame) -> bool:
    source = claims.get("primary_scoring_source")
    if not isinstance(source, Mapping):
        return False
    home_id, away_id = pregame.home_team.team_id, pregame.away_team.team_id
    predicted_team = _normalize_team_id(source.get("team_id"), home_id, away_id)
    if predicted_team is not None and _opposite_team_dominates(
        predicted_team, postgame, home_id, away_id
    ):
        return True
    predicted_segment = source.get("segment")
    if predicted_segment in ("starter", "bullpen"):
        if predicted_team is None:
            return False
        defensive_team = _opponent_team_id(predicted_team, home_id, away_id)
        starter_runs, bullpen_runs = _pitching_source_runs(
            postgame, defensive_team
        )
        scoring_runs = starter_runs + bullpen_runs
        observed_segment = "starter" if starter_runs >= bullpen_runs else "bullpen"
        opposite_runs = (
            bullpen_runs if observed_segment == "bullpen" else starter_runs
        )
        return (
            predicted_segment != observed_segment
            and opposite_runs / max(scoring_runs, 1) >= 0.6
        )
    return False


def _timing_inversion(claims, pregame, postgame) -> bool:
    source = claims.get("primary_scoring_source")
    if not isinstance(source, Mapping):
        return False
    expected = source.get("timing", source.get("expected"))
    home_id, away_id = pregame.home_team.team_id, pregame.away_team.team_id
    team_id = _normalize_team_id(source.get("team_id"), home_id, away_id)
    if expected == "first_five" and team_id is not None:
        first = (
            postgame.first_five_score.home if team_id == home_id else postgame.first_five_score.away
        )
        final = postgame.final_score.home if team_id == home_id else postgame.final_score.away
        return first == 0 and final > 0
    if expected == "late" and team_id is not None:
        if source.get("segment") != "bullpen":
            return False
        defensive_team = _opponent_team_id(team_id, home_id, away_id)
        entries = _observed_bullpen_entries(postgame, (home_id, away_id))
        return _early_hook_decided_first_five(
            postgame,
            defensive_team,
            entries[defensive_team],
            home_id=home_id,
            away_id=away_id,
        )
    return False


def _opponent_team_id(team_id, home_id, away_id):
    if team_id == home_id:
        return away_id
    if team_id == away_id:
        return home_id
    raise ValueError("team ID must identify a game team")


def _opposite_team_dominates(predicted_team, postgame, home_id, away_id):
    predicted_runs = (
        postgame.final_score.home
        if predicted_team == home_id
        else postgame.final_score.away
    )
    opposite_runs = (
        postgame.final_score.away
        if predicted_team == home_id
        else postgame.final_score.home
    )
    total_runs = predicted_runs + opposite_runs
    return opposite_runs / max(total_runs, 1) >= 0.6


def _pitching_source_runs(postgame, defensive_team_id):
    starter_runs = sum(
        line.runs
        for line in postgame.starter_lines
        if line.team_id == defensive_team_id
    )
    bullpen_runs = sum(
        line.runs
        for line in postgame.reliever_lines
        if line.team_id == defensive_team_id
    )
    return starter_runs, bullpen_runs


def _starter_inversion_from_claims(claims, pregame, postgame) -> bool:
    claim = claims.get("starter_survival")
    if not isinstance(claim, Mapping):
        return False
    lines = {line.team_id: line for line in postgame.starter_lines}
    return starter_collapse_inverted(
        claim.get("vulnerable_team_id"),
        lines,
        home_team_id=pregame.home_team.team_id,
        away_team_id=pregame.away_team.team_id,
    )


def _central_scenario_reversed(
    claims,
    *,
    starter_inversion: bool,
    primary_inversion: bool,
) -> bool:
    if starter_inversion:
        return True
    source = claims.get("primary_scoring_source")
    return (
        primary_inversion
        and isinstance(source, Mapping)
        and source.get("segment") in ("starter", "offense")
    )


def _primary_cause(
    components,
    claims,
    *,
    starter_inversion,
    projected_survivor_inversion=False,
    primary_inversion,
    timing_inversion,
    primary_source_supported=None,
    tags,
):
    if starter_inversion or projected_survivor_inversion:
        return PrimaryCause.STARTER
    if primary_inversion:
        source = claims.get("primary_scoring_source", {})
        segment = source.get("segment") if isinstance(source, Mapping) else None
        if segment == "bullpen":
            return PrimaryCause.BULLPEN_DEFENSE
        if segment == "starter":
            return PrimaryCause.STARTER
        if segment == "offense":
            return PrimaryCause.OFFENSE
        return PrimaryCause.DATA_UNCERTAINTY
    if timing_inversion:
        return PrimaryCause.SEGMENT_TRANSLATION
    if primary_source_supported is False:
        return PrimaryCause.DATA_UNCERTAINTY
    if any(item.value is None for item in components.values()):
        return PrimaryCause.DATA_UNCERTAINTY
    if "sequencing_conversion_loss" in tags:
        return PrimaryCause.EXTERNAL_VARIANCE

    grouped_losses = {
        PrimaryCause.STARTER: _component_loss(
            components, (ComponentName.STARTER_SURVIVAL,)
        ),
        PrimaryCause.OFFENSE: _component_loss(
            components,
            (ComponentName.TRAFFIC_CREATION, ComponentName.RUN_CONVERSION),
        ),
        PrimaryCause.BULLPEN_DEFENSE: _component_loss(
            components, (ComponentName.BULLPEN_TIMING_EFFECT,)
        ),
        PrimaryCause.SEGMENT_TRANSLATION: _component_loss(
            components,
            (ComponentName.SCORING_ENVIRONMENT, ComponentName.SIDE_MARGIN),
        ),
    }
    largest_loss = max(grouped_losses.values())
    if largest_loss == 0:
        return PrimaryCause.DATA_UNCERTAINTY
    return next(
        cause for cause, loss in grouped_losses.items() if loss == largest_loss
    )


def _component_loss(components, names) -> float:
    return sum(
        components[name].weight * (1.0 - components[name].value)
        for name in names
    )


def _artifact_components(components):
    return tuple(
        {
            "name": name,
            "score": None if item.value is None else round(item.value * 100, 2),
            "weight": item.weight,
            "scorable": item.value is not None,
            "evidence": _plain(item.evidence),
        }
        for name, item in components.items()
    )


def _audit_evidence(
    components,
    *,
    score,
    primary_source_supported,
    primary_source_inverted,
    starter_collapse_inverted,
    projected_survivor_inverted,
    timing_inverted,
    central_scenario_reversed,
    side_supported,
    scoring_environment_supported,
    minimum_components,
    minimum_original_weight,
    additional_ineligibility_reasons=(),
):
    minimum_components, minimum_original_weight = _validate_evidence_gates(
        minimum_components, minimum_original_weight
    )
    scorable = [item for item in components.values() if item.value is not None]
    scorable_weight = sum(item.weight for item in scorable)
    sufficient = (
        scorable_weight > 0
        and len(scorable) >= minimum_components
        and scorable_weight >= minimum_original_weight
    )
    reasons = list(additional_ineligibility_reasons)
    if not sufficient:
        reasons.append("insufficient_component_evidence")
    if score < 75:
        reasons.append("script_score_below_75")
    if not primary_source_supported:
        reasons.append("primary_scoring_source_unscorable")
    if primary_source_inverted:
        reasons.append("primary_source_inversion")
    if starter_collapse_inverted:
        reasons.append("starter_collapse_inversion")
    if projected_survivor_inverted:
        reasons.append("projected_survivor_inversion")
    if timing_inverted:
        reasons.append("timing_inversion")
    if central_scenario_reversed and not (
        primary_source_inverted or starter_collapse_inverted
    ):
        reasons.append("central_scenario_reversed")
    reasons = list(dict.fromkeys(reasons))
    return {
        "scorable_component_count": len(scorable),
        "scorable_original_weight": scorable_weight,
        "minimum_scorable_components": minimum_components,
        "minimum_original_weight": minimum_original_weight,
        "sufficient_for_score": sufficient,
        "primary_source_supported": primary_source_supported,
        "primary_source_inverted": primary_source_inverted,
        "starter_collapse_inverted": starter_collapse_inverted,
        "projected_survivor_inverted": projected_survivor_inverted,
        "timing_inverted": timing_inverted,
        "central_scenario_reversed": central_scenario_reversed,
        "side_supported": side_supported,
        "scoring_environment_supported": scoring_environment_supported,
        "score_meets_a_threshold": score >= 75,
        "a_eligible": not reasons,
        "a_ineligibility_reasons": reasons,
    }


def _with_v2_structured_defaults(pregame, claims):
    result = dict(claims)
    if "scoring_environment" not in result:
        total = pregame.prediction_intervals.total_runs
        result["scoring_environment"] = {
            "full_game": {"interval": [total.lower, total.upper]}
        }
    if "side_margin" not in result:
        full = next(
            item for item in pregame.segment_predictions if item.segment == Segment.FULL_GAME
        )
        winner = "tie" if full.home_win_probability == 0.5 else "HOME" if full.home_win_probability > 0.5 else "AWAY"
        result["side_margin"] = {"winner": winner}
    return result


def _audit_claims(pregame) -> Mapping[str, Any]:
    claims = pregame.features.get("audit_claims", {})
    return claims if isinstance(claims, Mapping) else {}


def _uses_explicit_claim_semantics(model_version: str) -> bool:
    tokens = tuple(
        token
        for token in re.split(r"[-_.]+", model_version.casefold())
        if token
    )
    return "legacy" in tokens or "v1" in tokens


def _pregame_eligibility_reasons(pregame) -> tuple[str, ...]:
    snapshots = pregame.source_snapshots
    captured_times = tuple(
        snapshot.captured_at
        for snapshot in snapshots
        if snapshot.captured_at is not None
    )
    leakage = pregame.generated_at >= pregame.scheduled_first_pitch or any(
        captured_at > pregame.generated_at
        or captured_at >= pregame.scheduled_first_pitch
        for captured_at in captured_times
    )
    insufficient = (
        pregame.phase != Phase.FINAL
        or not snapshots
        or any(
            snapshot.sha256 is None or snapshot.captured_at is None
            for snapshot in snapshots
        )
    )
    reasons = []
    if leakage:
        reasons.append("pregame_leakage")
    if insufficient:
        reasons.append("insufficient_pregame_evidence")
    return tuple(reasons)


def _component_weights(config) -> dict[ComponentName, int]:
    if config is None:
        return dict(DEFAULT_COMPONENT_WEIGHTS)
    audit = getattr(config, "audit", config)
    configured = getattr(audit, "component_weights", None)
    if configured is None:
        return dict(DEFAULT_COMPONENT_WEIGHTS)
    return {
        name: int(getattr(configured, field_name))
        for name, field_name in _CONFIG_WEIGHT_NAMES.items()
    }


def _evidence_gates(config) -> tuple[int, int]:
    if config is None:
        return MINIMUM_SCORABLE_COMPONENTS, MINIMUM_ORIGINAL_WEIGHT
    audit = getattr(config, "audit", config)
    return _validate_evidence_gates(
        getattr(audit, "minimum_components", MINIMUM_SCORABLE_COMPONENTS),
        getattr(audit, "minimum_original_weight", MINIMUM_ORIGINAL_WEIGHT),
    )


def _validate_evidence_gates(
    minimum_components: int, minimum_original_weight: int
) -> tuple[int, int]:
    if type(minimum_components) is not int or not 1 <= minimum_components <= 6:
        raise ValueError("minimum components must be an integer from 1 through 6")
    if (
        type(minimum_original_weight) is not int
        or not 0 <= minimum_original_weight <= 100
    ):
        raise ValueError("minimum original weight must be an integer from 0 through 100")
    return minimum_components, minimum_original_weight


def _coerce_artifacts(pregame, postgame):
    if type(pregame) is not PregameArtifact:
        pregame = PregameArtifact.model_validate(pregame)
    if type(postgame) is not PostgameArtifact:
        postgame = PostgameArtifact.model_validate(postgame)
    return pregame, postgame


def _validate_game_pair(pregame, postgame, reference) -> None:
    if pregame.game_id != postgame.game_id:
        raise ValueError("pregame and postgame game IDs must match")
    if (
        pregame.home_team.team_id != postgame.home_team.team_id
        or pregame.away_team.team_id != postgame.away_team.team_id
    ):
        raise ValueError("pregame and postgame team identities must match")
    if type(reference) is not ReferenceStatistics:
        raise TypeError("reference_stats must be an immutable ReferenceStatistics artifact")
    _validate_reference_artifact(reference)
    if postgame.reference_stats_revision != reference.content_hash:
        raise ValueError("postgame reference revision does not match grading reference")


def _segment_outcome(claim, actual) -> tuple[bool, float]:
    if "interval" in claim:
        lower, upper = _interval_endpoints(claim["interval"])
        if lower <= actual <= upper:
            return True, 0.0
        return False, min(abs(actual - lower), abs(actual - upper))
    direction, threshold = claim.get("direction"), claim.get("threshold")
    if direction not in ("over", "under") or threshold is None:
        raise ValueError("scoring claim requires an interval or over/under threshold")
    threshold = _finite(threshold, "scoring threshold")
    matched = actual > threshold if direction == "over" else actual < threshold
    return matched, 0.0 if matched else abs(actual - threshold)


def _observed_bullpen_entries(postgame, team_ids):
    result = {team_id: None for team_id in team_ids}
    for line in postgame.reliever_lines:
        current = result[line.team_id]
        if current is None or line.entry_inning < current:
            result[line.team_id] = line.entry_inning
    return result


def _observed_relief(postgame, team_ids):
    team_ids = tuple(team_ids)
    relief_runs = {team_id: 0.0 for team_id in team_ids}
    relief_outs = {team_id: 0 for team_id in team_ids}
    for line in postgame.reliever_lines:
        relief_runs[line.team_id] += line.runs
        relief_outs[line.team_id] += line.outs
    return {
        team_id: (relief_runs[team_id], relief_outs[team_id] / 3.0)
        for team_id in team_ids
    }


def _early_hook_decided_first_five(
    postgame, team_id, entry_inning, *, home_id, away_id
):
    if entry_inning is None or entry_inning > 5:
        return False
    starters = {line.team_id: line for line in postgame.starter_lines}
    starter = starters.get(team_id)
    if starter is None:
        return False
    if team_id == home_id:
        runs_allowed = postgame.first_five_score.away
        runs_scored = postgame.first_five_score.home
    elif team_id == away_id:
        runs_allowed = postgame.first_five_score.home
        runs_scored = postgame.first_five_score.away
    else:
        return False
    deficit = runs_allowed - runs_scored
    bullpen_runs = max(0, runs_allowed - starter.runs)
    addition_decided_deficit = deficit > 0 and bullpen_runs >= deficit
    suppression_preserved_lead = deficit < 0 and bullpen_runs == 0
    return addition_decided_deficit or suppression_preserved_lead


def _winner_value(value, home_id, away_id):
    if value == "tie":
        return "tie"
    normalized = _normalize_team_id(value, home_id, away_id)
    if normalized is None:
        raise ValueError("winner claim must name HOME, AWAY, tie, or a team ID")
    return normalized


def _legacy_underdog_cover_team(claim, home_id, away_id):
    if claim.get("cover") not in (1.5, "+1.5", "plus_1_5"):
        return None
    for key in ("underdog_team_id", "underdog", "team_id"):
        if key in claim:
            return _normalize_team_id(claim[key], home_id, away_id)
    return None


def _observed_winner(home_runs, away_runs, home_id, away_id):
    if home_runs == away_runs:
        return "tie"
    return home_id if home_runs > away_runs else away_id


def _normalize_team_id(value, home_id, away_id):
    if value is None:
        return None
    if value in (home_id, "HOME", "home"):
        return home_id
    if value in (away_id, "AWAY", "away"):
        return away_id
    return None


def _damage_label(home_runs, away_runs, claim):
    explicit = claim.get("primary_damage") if isinstance(claim, Mapping) else None
    if explicit in ("home", "away", "balanced"):
        return explicit
    if home_runs is None or away_runs is None:
        raise ValueError("conversion claim requires expected runs or primary_damage")
    if home_runs >= away_runs + 0.5:
        return "home"
    if away_runs >= home_runs + 0.5:
        return "away"
    return "balanced"


def _starter_collapsed(line) -> bool:
    return line.outs < 15 or line.runs >= 4


def _starter_general_risk_supported(vulnerable, opponent) -> bool:
    return (
        vulnerable.outs <= opponent.outs
        and vulnerable.runs >= opponent.runs
        and (
            vulnerable.outs < opponent.outs
            or vulnerable.runs > opponent.runs
        )
    )


def _projected_survivor_inverted(
    claim, lines, *, home_team_id: str, away_team_id: str
) -> bool:
    for side, team_id, opponent_id in (
        ("home", home_team_id, away_team_id),
        ("away", away_team_id, home_team_id),
    ):
        projection = claim.get(side)
        if not isinstance(projection, Mapping):
            continue
        if "expected_outs" not in projection or "expected_runs" not in projection:
            continue
        expected_outs = _finite(projection["expected_outs"], "expected outs")
        expected_runs = _finite(projection["expected_runs"], "expected runs")
        line = lines.get(team_id)
        opponent = lines.get(opponent_id)
        if line is None or opponent is None:
            continue
        projected_to_survive = expected_outs >= 15 and expected_runs < 4
        collapsed_before_five = line.outs < 15 and line.runs >= 4
        if (
            projected_to_survive
            and collapsed_before_five
            and not _starter_collapsed(opponent)
        ):
            return True
    return False


def _component_supported(item: ComponentResult) -> bool:
    return item.value is not None and item.value > 0


def _unscorable(weight, reason):
    return ComponentResult(None, weight, {"scorable": False, "reason": reason})


def _malformed_claim(weight, component):
    return _unscorable(weight, f"malformed_explicit_{component}_claim")


def _traffic_class(value):
    if value not in ("low", "neutral", "high"):
        raise ValueError("traffic/conversion class must be low, neutral, or high")
    return value


def _class_rank(value):
    return {"low": 0.0, "neutral": 1.0, "high": 2.0}[value]


def _ordering(home, away):
    return "home" if home > away else "away" if away > home else "tie"


def _bullpen_timing_value(value):
    if value in ("early", "normal", "late"):
        return value
    if value is None or value == "none":
        return None
    if type(value) is not int or value < 1:
        raise ValueError(
            "predicted bullpen entry must be early, normal, late, a positive inning, or none"
        )
    return value


def _bullpen_timing_matches(predicted, observed):
    if predicted == "early":
        return observed is not None and 1 <= observed <= 5
    if predicted == "normal":
        return observed is not None and 6 <= observed <= 7
    if predicted == "late":
        return observed is not None and 8 <= observed <= 9
    return bullpen_entry_matches(predicted, observed)


def _legacy_claim_team(claim, side_ids, *, keys):
    for key in keys:
        if key in claim:
            return _normalize_team_id(
                claim[key], side_ids["home"], side_ids["away"]
            )
    return None


def _legacy_bullpen_effect(claim, side_ids):
    team_id = _legacy_claim_team(
        claim, side_ids, keys=("effect_team_id", "team_id", "side")
    )
    direction = claim.get(
        "effect", claim.get("effect_direction", claim.get("direction"))
    )
    if team_id is None or direction not in ("suppresses", "adds"):
        return None
    return team_id, direction


def _total_result(actual, threshold, direction):
    if actual == threshold:
        return "PUSH"
    selected_won = actual > threshold if direction == "over" else actual < threshold
    return "WIN" if selected_won else "LOSS"


def _interval_endpoints(interval):
    if isinstance(interval, Mapping):
        lower, upper = interval.get("lower"), interval.get("upper")
    elif hasattr(interval, "lower") and hasattr(interval, "upper"):
        lower, upper = interval.lower, interval.upper
    elif isinstance(interval, (tuple, list)) and len(interval) == 2:
        lower, upper = interval
    else:
        raise ValueError("interval must provide lower and upper endpoints")
    lower = _finite(lower, "interval lower")
    upper = _finite(upper, "interval upper")
    if lower > upper:
        raise ValueError("interval lower endpoint cannot exceed upper endpoint")
    return lower, upper


def _cutpoint_values(cutpoints):
    if type(cutpoints) is not TertileCutpoints:
        raise TypeError("cutpoints must be frozen TertileCutpoints")
    lower = _finite(cutpoints.lower, "lower cutpoint")
    upper = _finite(cutpoints.upper, "upper cutpoint")
    if lower > upper:
        raise ValueError("lower cutpoint cannot exceed upper cutpoint")
    return lower, upper


def _plain(value):
    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_plain(item) for item in value]
    return value


def _finite(value, label):
    if type(value) not in (int, float) or type(value) is bool or not math.isfinite(value):
        raise ValueError(f"{label} must be a finite number")
    return float(value)


def _nonnegative_number(value, label):
    number = _finite(value, label)
    if number < 0:
        raise ValueError(f"{label} cannot be negative")
    return number


__all__ = [
    "ComponentResult",
    "FinalGrade",
    "InsufficientEvidence",
    "assign_grade",
    "baseruns_supports_class",
    "build_component_results",
    "bullpen_effect_class",
    "bullpen_entry_matches",
    "classify_tertile",
    "decisive_bullpen_effect",
    "finalize_grade",
    "grade_game",
    "interval_contains",
    "margin_class",
    "observed_margin_class",
    "starter_collapse_inverted",
    "weighted_script_score",
]
