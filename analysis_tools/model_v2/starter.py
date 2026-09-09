"""Explainable starter workload, survival, and collapse projections."""

from collections import defaultdict
import csv
from dataclasses import dataclass
import math
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np

from .live_sources import _MaterializationError, _materialize_live_value


COUNT_TARGETS = (
    "outs",
    "batters_faced",
    "hits",
    "walks_hbp",
    "home_runs",
    "strikeouts",
    "runs",
)
EXIT_THRESHOLDS = (4, 5, 6)
COLLAPSE_PATHS = (
    "hit_heavy",
    "walk_heavy",
    "hr_heavy",
    "mixed_collapse",
    "command_suppression",
    "traffic_survivor",
)
_MUTUALLY_EXCLUSIVE_COLLAPSE_PATHS = COLLAPSE_PATHS[:4]
_ROLES = ("established_starter", "swingman", "opener", "unknown_starter")
_FEATURES = (
    "season_k_rate",
    "recent_k_rate",
    "season_bb_rate",
    "recent_bb_rate",
    "season_hr_rate",
    "recent_hr_rate",
    "season_contact_rate",
    "recent_contact_rate",
    "pitch_count_norm",
    "rest_days_norm",
    "pitch_mix_quality",
    "pitch_mix_coverage",
    "role_certainty",
    "opponent_traffic",
    "opponent_damage",
    "opponent_history_damage",
    "tto_2",
    "tto_3",
)
_COEFFICIENT_KEYS = ("intercept", *_FEATURES)
_DEFAULT_LEAGUE = {
    "season_k_rate": 0.22,
    "recent_k_rate": 0.22,
    "season_bb_rate": 0.09,
    "recent_bb_rate": 0.09,
    "season_hr_rate": 0.035,
    "recent_hr_rate": 0.035,
    "season_contact_rate": 0.72,
    "recent_contact_rate": 0.72,
    "pitch_mix_quality": 0.65,
    "opponent_traffic": 0.32,
    "opponent_damage": 0.36,
}
PITCHER_ONLY_RATIO_SAFETY_MIN = 0.25
PITCHER_ONLY_RATIO_SAFETY_MAX = 4.0


class StarterProjectionError(ValueError):
    """Raised when a live starter projection input is not trustworthy."""


@dataclass(frozen=True)
class StarterProjection:
    starter_id: str
    role: str
    expected_outs: float
    expected_batters_faced: float
    expected_hits: float
    expected_walks_hbp: float
    expected_home_runs: float
    expected_strikeouts: float
    expected_runs: float
    exit_before_4: float
    exit_before_5: float
    exit_before_6: float
    collapse_paths: dict[str, float]
    collapse_probability: float
    command_suppression: float
    traffic_survivor: float
    pitcher_only_traffic_ratio: float
    pitcher_only_damage_ratio: float
    pitcher_only_ratio_bounds_status: str
    uncertainty: float
    pitch_mix_adjustment: float
    pitch_mix_uncertainty: float
    role_prior_expected_outs: float

    @property
    def expected_ip(self) -> float:
        return self.expected_outs / 3.0

    @property
    def expected_bf(self) -> float:
        return self.expected_batters_faced

    @property
    def expected_h(self) -> float:
        return self.expected_hits

    @property
    def expected_bb_hbp(self) -> float:
        return self.expected_walks_hbp

    @property
    def expected_hr(self) -> float:
        return self.expected_home_runs

    @property
    def expected_so(self) -> float:
        return self.expected_strikeouts

    @property
    def exit_probabilities(self) -> dict[str, float]:
        return {
            "before_4": self.exit_before_4,
            "before_5": self.exit_before_5,
            "before_6": self.exit_before_6,
        }

    def to_dict(self) -> dict[str, Any]:
        result = {
            "starter_id": self.starter_id,
            "role": self.role,
            "expected_outs": self.expected_outs,
            "expected_ip": self.expected_ip,
            "expected_batters_faced": self.expected_batters_faced,
            "expected_bf": self.expected_batters_faced,
            "expected_hits": self.expected_hits,
            "expected_h": self.expected_hits,
            "expected_walks_hbp": self.expected_walks_hbp,
            "expected_bb_hbp": self.expected_walks_hbp,
            "expected_home_runs": self.expected_home_runs,
            "expected_hr": self.expected_home_runs,
            "expected_strikeouts": self.expected_strikeouts,
            "expected_so": self.expected_strikeouts,
            "expected_runs": self.expected_runs,
            "exit_before_4": self.exit_before_4,
            "exit_before_5": self.exit_before_5,
            "exit_before_6": self.exit_before_6,
            "collapse_paths": dict(self.collapse_paths),
            "collapse_probability": self.collapse_probability,
            "command_suppression": self.command_suppression,
            "traffic_survivor": self.traffic_survivor,
            "pitcher_only_traffic_ratio": self.pitcher_only_traffic_ratio,
            "pitcher_only_damage_ratio": self.pitcher_only_damage_ratio,
            "pitcher_only_ratio_bounds_status": (
                self.pitcher_only_ratio_bounds_status
            ),
            "uncertainty": self.uncertainty,
            "pitch_mix_adjustment": self.pitch_mix_adjustment,
            "pitch_mix_uncertainty": self.pitch_mix_uncertainty,
            "role_prior_expected_outs": self.role_prior_expected_outs,
        }
        return result


@dataclass
class StarterModel:
    coefficients: dict[str, Any]
    role_priors: dict[str, dict[str, float]]
    league_priors: dict[str, float]
    profiles: dict[str, dict[str, Any]]
    uncertainty: dict[str, float]
    pitcher_only_ratio_bounds: Mapping[str, Mapping[str, float]] | None = None
    feature_names: tuple[str, ...] = _COEFFICIENT_KEYS
    prior_strength: float = 6.0
    ridge_alpha: float = 4.0

    def project(
        self,
        starter: str | Mapping[str, Any],
        *,
        opponent: Mapping[str, Any] | None = None,
    ) -> StarterProjection:
        profile = self._profile(starter)
        ratio_bounds = _validated_pitcher_only_ratio_bounds(
            self.pitcher_only_ratio_bounds
        )
        pitcher_only_traffic_ratio, pitcher_only_damage_ratio = (
            _pitcher_only_posterior_ratios(
                profile,
                self.league_priors,
                prior_strength=self.prior_strength,
                ratio_bounds=ratio_bounds,
            )
        )
        ratio_bounds_status = "fitted" if ratio_bounds is not None else "legacy_neutral"
        opponent_values = _opponent_values(opponent, self.league_priors)
        features = _feature_vector(profile, opponent_values, self.league_priors)
        role = profile["role"]
        prior = self.role_priors[role]
        appearances = max(0, int(profile["appearances"]))
        confidence = appearances / (appearances + self.prior_strength)

        predicted: dict[str, float] = {}
        for target in COUNT_TARGETS:
            raw = _dot(self.coefficients["counts"][target], features)
            regularized = prior[target] + confidence * (raw - prior[target])
            predicted[target] = max(0.0, float(regularized))

        # Keep the count ledger coherent even when a sparse fit extrapolates.
        expected_outs = min(27.0, predicted["outs"])
        expected_bf = max(expected_outs, predicted["batters_faced"])
        expected_hits = min(expected_bf, predicted["hits"])
        expected_walks_hbp = min(expected_bf, predicted["walks_hbp"])
        expected_home_runs = min(expected_hits, predicted["home_runs"])
        expected_strikeouts = min(expected_bf, predicted["strikeouts"])
        expected_runs = predicted["runs"]

        damage_delta = opponent_values["damage_rate"] - self.league_priors["opponent_damage"]
        traffic_delta = opponent_values["traffic_rate"] - self.league_priors["opponent_traffic"]
        expected_runs += 4.0 * damage_delta + 1.5 * traffic_delta
        expected_runs = max(0.0, expected_runs)

        exit_raw = []
        for threshold in EXIT_THRESHOLDS:
            raw = _sigmoid(_dot(self.coefficients["exits"][str(threshold)], features))
            exit_raw.append(raw)
        exit_before_4, exit_before_5, exit_before_6 = _monotonic(exit_raw)

        pitch_mix_opportunities = int(profile["pitch_mix_opportunities"])
        if pitch_mix_opportunities > 0 and profile["pitch_mix_quality"] is not None:
            pitch_mix_confidence = pitch_mix_opportunities / (pitch_mix_opportunities + 40.0)
            pitch_mix_adjustment = (
                float(profile["pitch_mix_quality"])
                - self.league_priors["pitch_mix_quality"]
            ) * pitch_mix_confidence
            pitch_mix_uncertainty = 1.0 / math.sqrt(pitch_mix_opportunities)
        else:
            # Missing opportunities have no directional effect, only uncertainty.
            pitch_mix_adjustment = 0.0
            pitch_mix_uncertainty = 1.0

        uncertainty = self.uncertainty.get(role, 1.0)
        uncertainty += 1.0 / math.sqrt(max(1, appearances))
        uncertainty += 0.35 * pitch_mix_uncertainty
        uncertainty += 0.5 * (1.0 - float(profile["role_certainty"]))

        collapse_paths, collapse_probability, command_suppression, traffic_survivor = (
            _collapse_paths(
                expected_runs=expected_runs,
                expected_outs=expected_outs,
                expected_bf=expected_bf,
                expected_hits=expected_hits,
                expected_walks_hbp=expected_walks_hbp,
                expected_home_runs=expected_home_runs,
                expected_strikeouts=expected_strikeouts,
                opponent=opponent_values,
                component_hit_rate=_rate(
                    profile["hits"] / max(1.0, profile["batters_faced"]), 0.22
                ),
                component_walk_rate=_rate(
                    profile["walks_hbp"] / max(1.0, profile["batters_faced"]), 0.09
                ),
                component_hr_rate=_rate(
                    profile["home_runs"] / max(1.0, profile["batters_faced"]), 0.035
                ),
                component_k_rate=_rate(
                    profile["strikeouts"] / max(1.0, profile["batters_faced"]), 0.22
                ),
            )
        )
        collapse_paths["command_suppression"] = command_suppression
        collapse_paths["traffic_survivor"] = traffic_survivor

        return StarterProjection(
            starter_id=profile["starter_id"],
            role=role,
            expected_outs=expected_outs,
            expected_batters_faced=expected_bf,
            expected_hits=expected_hits,
            expected_walks_hbp=expected_walks_hbp,
            expected_home_runs=expected_home_runs,
            expected_strikeouts=expected_strikeouts,
            expected_runs=expected_runs,
            exit_before_4=exit_before_4,
            exit_before_5=exit_before_5,
            exit_before_6=exit_before_6,
            collapse_paths=collapse_paths,
            collapse_probability=collapse_probability,
            command_suppression=command_suppression,
            traffic_survivor=traffic_survivor,
            pitcher_only_traffic_ratio=pitcher_only_traffic_ratio,
            pitcher_only_damage_ratio=pitcher_only_damage_ratio,
            pitcher_only_ratio_bounds_status=ratio_bounds_status,
            uncertainty=uncertainty,
            pitch_mix_adjustment=pitch_mix_adjustment,
            pitch_mix_uncertainty=pitch_mix_uncertainty,
            role_prior_expected_outs=prior["outs"],
        )

    def _profile(self, starter: str | Mapping[str, Any]) -> dict[str, Any]:
        if isinstance(starter, str):
            try:
                return self.profiles[starter]
            except KeyError as exc:
                raise KeyError(f"unknown starter ID: {starter}") from exc
        return _normalize_row(starter, starter_index=0)

    def to_dict(self) -> dict[str, Any]:
        return {
            "feature_names": list(self.feature_names),
            "prior_strength": self.prior_strength,
            "ridge_alpha": self.ridge_alpha,
            "coefficients": self.coefficients,
            "role_priors": self.role_priors,
            "league_priors": self.league_priors,
            "uncertainty": self.uncertainty,
            "pitcher_only_ratio_bounds": self.pitcher_only_ratio_bounds,
        }


def load_starter_training(path: Path) -> tuple[dict[str, Any], ...]:
    """Load a compact, schema-labelled starter training CSV."""
    with path.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames or "pitcher_id" not in reader.fieldnames:
            raise ValueError("starter training must include pitcher_id")
        return tuple(_normalize_row(row, starter_index=index) for index, row in enumerate(reader))


def fit_starter_model(
    rows: Sequence[Mapping[str, Any] | Any],
    *,
    prior_strength: float = 6.0,
    ridge_alpha: float = 4.0,
    pitcher_only_ratio_bounds: Mapping[str, Mapping[str, float]] | None = None,
) -> StarterModel:
    """Fit regularized count and ordered exit estimators from starter rows."""
    if not rows:
        raise ValueError("starter training must contain at least one row")
    if prior_strength <= 0 or ridge_alpha <= 0:
        raise ValueError("regularization strengths must be positive")
    validated_ratio_bounds = _validated_pitcher_only_ratio_bounds(
        pitcher_only_ratio_bounds
    )
    normalized = tuple(
        _normalize_row(row, starter_index=index) for index, row in enumerate(rows)
    )
    league = dict(_DEFAULT_LEAGUE)
    for feature in _DEFAULT_LEAGUE:
        values = [row[feature] for row in normalized if row[feature] is not None]
        if values:
            league[feature] = float(sum(values) / len(values))
    target_means = {
        target: float(sum(row[target] for row in normalized) / len(normalized))
        for target in COUNT_TARGETS
    }
    league.update(target_means)
    league["pitch_mix_quality"] = max(
        0.0, min(1.0, league.get("pitch_mix_quality", _DEFAULT_LEAGUE["pitch_mix_quality"]))
    )

    feature_matrix = np.vstack(
        [_feature_vector(row, _opponent_values(None, league), league) for row in normalized]
    )
    counts: dict[str, dict[str, float]] = {}
    for target in COUNT_TARGETS:
        counts[target] = _fit_ridge(feature_matrix, [row[target] for row in normalized], ridge_alpha)

    exits: dict[str, dict[str, float]] = {}
    for threshold in EXIT_THRESHOLDS:
        labels = [float(row["outs"] < threshold * 3) for row in normalized]
        exits[str(threshold)] = _fit_logistic(feature_matrix, labels, ridge_alpha)

    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in normalized:
        grouped[row["role"]].append(row)
    role_priors: dict[str, dict[str, float]] = {}
    for role in _ROLES:
        role_rows = grouped.get(role) or normalized
        role_priors[role] = {
            target: float(sum(row[target] for row in role_rows) / len(role_rows))
            for target in COUNT_TARGETS
        }
        role_priors[role]["sample_size"] = float(len(role_rows))
        role_priors[role]["expected_outs"] = role_priors[role]["outs"]

    profiles = {
        starter_id: _aggregate_profile(starter_rows)
        for starter_id, starter_rows in _group_by_starter(normalized).items()
    }
    uncertainty = {}
    for role in _ROLES:
        role_rows = grouped.get(role) or normalized
        residual = []
        for target in COUNT_TARGETS:
            residual.extend(
                abs(float(row[target]) - target_means[target]) for row in role_rows
            )
        uncertainty[role] = (sum(residual) / max(1, len(residual))) / 10.0

    return StarterModel(
        coefficients={"counts": counts, "exits": exits},
        role_priors=role_priors,
        league_priors=league,
        profiles=profiles,
        uncertainty=uncertainty,
        pitcher_only_ratio_bounds=validated_ratio_bounds,
        prior_strength=prior_strength,
        ridge_alpha=ridge_alpha,
    )


def project_starter(
    model: StarterModel,
    starter: str | Mapping[str, Any],
    *,
    opponent: Mapping[str, Any] | None = None,
) -> StarterProjection:
    return model.project(starter, opponent=opponent)


def project_live_starter(
    profile: Mapping[str, Any],
    prior_means: Mapping[str, Any],
    prior_strength: float,
    opponent: Mapping[str, Any],
    *,
    pitcher_only_ratio_bounds: Mapping[str, Mapping[str, float]] | None = None,
) -> StarterProjection:
    """Project one live starter from aggregate counts and fitted priors."""

    try:
        profile = _materialize_live_value(profile)
        prior_means = _materialize_live_value(prior_means)
        opponent = _materialize_live_value(opponent)
        pitcher_only_ratio_bounds = _materialize_live_value(
            pitcher_only_ratio_bounds
        )
    except _MaterializationError as error:
        raise StarterProjectionError(
            "could not materialize live starter projection input: "
            f"{error}"
        ) from error
    return _project_live_starter(
        profile,
        prior_means,
        prior_strength,
        opponent,
        pitcher_only_ratio_bounds=pitcher_only_ratio_bounds,
    )


def _project_live_starter(
    profile: Mapping[str, Any],
    prior_means: Mapping[str, Any],
    prior_strength: float,
    opponent: Mapping[str, Any],
    *,
    pitcher_only_ratio_bounds: Mapping[str, Mapping[str, float]] | None,
) -> StarterProjection:
    if not isinstance(profile, Mapping):
        raise StarterProjectionError("profile must be a mapping")
    if not isinstance(prior_means, Mapping):
        raise StarterProjectionError("prior_means must be a mapping")
    if not isinstance(opponent, Mapping):
        raise StarterProjectionError("opponent must be a mapping")

    strength = _live_positive_number(prior_strength, "prior_strength")
    ratio_bounds = _validated_pitcher_only_ratio_bounds(
        pitcher_only_ratio_bounds
    )
    appearances = profile.get("appearances")
    if type(appearances) is not int or appearances <= 0:
        raise StarterProjectionError("appearances must be a positive integer")
    appearances_float = _live_nonnegative_number(appearances, "appearances")

    required_targets = (
        *COUNT_TARGETS,
        *(f"exit_before_{inning}" for inning in EXIT_THRESHOLDS),
    )
    priors = {
        target: _live_nonnegative_number(
            prior_means.get(target), f"prior_means.{target}"
        )
        for target in required_targets
    }
    observed = {
        target: _live_nonnegative_number(profile.get(target), f"profile.{target}")
        for target in COUNT_TARGETS
    }
    _validate_live_count_ledger(priors, "prior_means")
    _validate_live_count_ledger(observed, "profile")
    if priors["outs"] > 27.0:
        raise StarterProjectionError("prior_means.outs cannot exceed 27")
    if observed["outs"] > 27.0 * appearances:
        raise StarterProjectionError("profile.outs cannot exceed 27 per appearance")

    prior_exits = [
        priors[f"exit_before_{inning}"] for inning in EXIT_THRESHOLDS
    ]
    if any(value > 1.0 for value in prior_exits):
        raise StarterProjectionError("prior exit means must not exceed 1")
    if prior_exits != sorted(prior_exits):
        raise StarterProjectionError("prior exit means must be monotonic")

    def posterior(target: str, observed_total: float) -> float:
        return _stable_count_posterior(
            observed_total=observed_total,
            opportunities=appearances_float,
            prior_mean=priors[target],
            prior_strength=strength,
        )

    predicted = {
        target: posterior(target, observed[target]) for target in COUNT_TARGETS
    }
    pitcher_only_traffic_ratio, pitcher_only_damage_ratio = (
        _pitcher_only_posterior_ratios(
            profile,
            priors,
            prior_strength=strength,
            ratio_bounds=ratio_bounds,
        )
    )
    ratio_bounds_status = "fitted" if ratio_bounds is not None else "legacy_neutral"
    expected_outs = min(27.0, predicted["outs"])
    expected_bf = max(expected_outs, predicted["batters_faced"])
    expected_hits = min(expected_bf, predicted["hits"])
    expected_walks_hbp = min(expected_bf, predicted["walks_hbp"])
    expected_home_runs = min(expected_hits, predicted["home_runs"])
    expected_strikeouts = min(expected_bf, predicted["strikeouts"])
    expected_runs = predicted["runs"]

    exit_targets = tuple(
        f"exit_before_{inning}" for inning in EXIT_THRESHOLDS
    )
    exit_count_fields = tuple(target in profile for target in exit_targets)
    has_exit_opportunities = "exit_opportunities" in profile
    if any(exit_count_fields) and not all(exit_count_fields):
        raise StarterProjectionError(
            "profile exit history fields must be provided together"
        )
    if has_exit_opportunities and not all(exit_count_fields):
        raise StarterProjectionError(
            "profile exit history fields must be provided together"
        )
    if not any(exit_count_fields) and not has_exit_opportunities:
        exit_values = list(prior_exits)
    elif not has_exit_opportunities:
        legacy_counts = [
            _live_nonnegative_number(profile[target], f"profile.{target}")
            for target in exit_targets
        ]
        if any(count > appearances for count in legacy_counts):
            raise StarterProjectionError(
                "profile exit counts cannot exceed appearances"
            )
        if legacy_counts != sorted(legacy_counts):
            raise StarterProjectionError("profile exit counts must be monotonic")
        exit_values = [
            posterior(target, count)
            for target, count in zip(exit_targets, legacy_counts)
        ]
    else:
        exit_opportunities = _live_nonnegative_integer(
            profile["exit_opportunities"], "profile.exit_opportunities"
        )
        exit_counts = [
            _live_nonnegative_integer(profile[target], f"profile.{target}")
            for target in exit_targets
        ]
        if exit_opportunities > appearances:
            raise StarterProjectionError(
                "profile.exit_opportunities cannot exceed appearances"
            )
        if any(count > exit_opportunities for count in exit_counts):
            raise StarterProjectionError(
                "profile exit counts cannot exceed exit_opportunities"
            )
        if exit_counts != sorted(exit_counts):
            raise StarterProjectionError("profile exit counts must be monotonic")
        if exit_opportunities == 0:
            exit_values = list(prior_exits)
        else:
            exit_values = [
                _stable_count_posterior(
                    observed_total=count,
                    opportunities=float(exit_opportunities),
                    prior_mean=priors[target],
                    prior_strength=strength,
                )
                for target, count in zip(exit_targets, exit_counts)
            ]
    exit_before_4, exit_before_5, exit_before_6 = exit_values

    opponent_values = {
        "traffic_rate": _live_rate(
            opponent.get("traffic_rate"), "opponent.traffic_rate"
        ),
        "damage_rate": _live_rate(
            opponent.get("damage_rate"), "opponent.damage_rate"
        ),
    }
    traffic = (expected_hits + expected_walks_hbp) / max(expected_bf, 1.0)
    damage = expected_runs / max(expected_hits + expected_walks_hbp, 1.0)
    if not all(math.isfinite(value) for value in (traffic, damage)):
        raise StarterProjectionError("starter traffic and damage rates must be finite")
    collapse_paths, collapse_probability, command_suppression, traffic_survivor = (
        _collapse_paths(
            expected_runs=expected_runs,
            expected_outs=expected_outs,
            expected_bf=expected_bf,
            expected_hits=expected_hits,
            expected_walks_hbp=expected_walks_hbp,
            expected_home_runs=expected_home_runs,
            expected_strikeouts=expected_strikeouts,
            opponent=opponent_values,
            component_hit_rate=expected_hits / max(expected_bf, 1.0),
            component_walk_rate=expected_walks_hbp / max(expected_bf, 1.0),
            component_hr_rate=expected_home_runs / max(expected_bf, 1.0),
            component_k_rate=expected_strikeouts / max(expected_bf, 1.0),
        )
    )
    collapse_paths["command_suppression"] = command_suppression
    collapse_paths["traffic_survivor"] = traffic_survivor

    starter_id = profile.get("starter_id", profile.get("pitcher_id"))
    if not isinstance(starter_id, str) or not starter_id.strip():
        raise StarterProjectionError("profile starter_id must be a non-empty string")
    role = _canonical_role(profile.get("role", "unknown_starter"))
    pitch_mix_opportunities = profile.get("pitch_mix_opportunities", 0)
    if type(pitch_mix_opportunities) is not int or pitch_mix_opportunities < 0:
        raise StarterProjectionError(
            "profile.pitch_mix_opportunities must be a nonnegative integer"
        )
    confidence = appearances / (appearances + strength)
    pitch_mix_uncertainty = (
        1.0 / math.sqrt(pitch_mix_opportunities)
        if pitch_mix_opportunities
        else 1.0
    )
    uncertainty = (1.0 - confidence) + 0.35 * pitch_mix_uncertainty

    return StarterProjection(
        starter_id=starter_id.strip(),
        role=role,
        expected_outs=expected_outs,
        expected_batters_faced=expected_bf,
        expected_hits=expected_hits,
        expected_walks_hbp=expected_walks_hbp,
        expected_home_runs=expected_home_runs,
        expected_strikeouts=expected_strikeouts,
        expected_runs=expected_runs,
        exit_before_4=exit_before_4,
        exit_before_5=exit_before_5,
        exit_before_6=exit_before_6,
        collapse_paths=collapse_paths,
        collapse_probability=collapse_probability,
        command_suppression=command_suppression,
        traffic_survivor=traffic_survivor,
        pitcher_only_traffic_ratio=pitcher_only_traffic_ratio,
        pitcher_only_damage_ratio=pitcher_only_damage_ratio,
        pitcher_only_ratio_bounds_status=ratio_bounds_status,
        uncertainty=uncertainty,
        pitch_mix_adjustment=0.0,
        pitch_mix_uncertainty=pitch_mix_uncertainty,
        role_prior_expected_outs=priors["outs"],
    )


def _stable_count_posterior(
    *,
    observed_total: float,
    opportunities: float,
    prior_mean: float,
    prior_strength: float,
) -> float:
    scale = max(opportunities, prior_strength)
    denominator = opportunities / scale + prior_strength / scale
    posterior = math.fsum(
        (
            observed_total / scale / denominator,
            prior_mean * (prior_strength / scale) / denominator,
        )
    )
    if not math.isfinite(posterior):
        raise StarterProjectionError("starter posterior must be finite")
    return posterior


def _pitcher_only_posterior_ratios(
    profile: Mapping[str, Any],
    priors: Mapping[str, Any],
    *,
    prior_strength: float,
    ratio_bounds: Mapping[str, Mapping[str, float]] | None,
) -> tuple[float, float]:
    """Return bounded starter-only traffic and damage ratios."""

    if ratio_bounds is None:
        return 1.0, 1.0

    appearances = float(profile["appearances"])

    def posterior(target: str) -> float:
        return _stable_count_posterior(
            observed_total=float(profile[target]),
            opportunities=appearances,
            prior_mean=float(priors[target]),
            prior_strength=prior_strength,
        )

    posterior_bf = posterior("batters_faced")
    posterior_traffic = posterior("hits") + posterior("walks_hbp")
    posterior_runs = posterior("runs")
    prior_bf = float(priors["batters_faced"])
    prior_traffic = float(priors["hits"]) + float(priors["walks_hbp"])
    if prior_bf <= 0.0 or prior_traffic <= 0.0 or float(priors["runs"]) <= 0.0:
        raise StarterProjectionError(
            "starter priors cannot define pitcher-only ratios"
        )
    traffic_ratio = (
        posterior_traffic / max(posterior_bf, 1e-12)
    ) / (prior_traffic / prior_bf)
    damage_ratio = (
        posterior_runs / max(posterior_traffic, 1e-12)
    ) / (float(priors["runs"]) / prior_traffic)
    return (
        max(
            ratio_bounds["traffic"]["lower"],
            min(ratio_bounds["traffic"]["upper"], traffic_ratio),
        ),
        max(
            ratio_bounds["damage"]["lower"],
            min(ratio_bounds["damage"]["upper"], damage_ratio),
        ),
    )


def _validated_pitcher_only_ratio_bounds(
    value: Mapping[str, Mapping[str, float]] | None,
) -> dict[str, dict[str, float]] | None:
    if value is None:
        return None
    if not isinstance(value, Mapping) or set(value) != {"traffic", "damage"}:
        raise StarterProjectionError(
            "pitcher-only ratio bounds must define traffic and damage"
        )
    result: dict[str, dict[str, float]] = {}
    for metric in ("traffic", "damage"):
        raw = value[metric]
        if not isinstance(raw, Mapping) or set(raw) != {"lower", "upper"}:
            raise StarterProjectionError(
                f"pitcher-only ratio bounds.{metric} must define lower and upper"
            )
        lower = _live_positive_number(
            raw["lower"], f"pitcher-only ratio bounds.{metric}.lower"
        )
        upper = _live_positive_number(
            raw["upper"], f"pitcher-only ratio bounds.{metric}.upper"
        )
        if lower > 1.0 or upper < 1.0 or lower > upper:
            raise StarterProjectionError(
                f"pitcher-only ratio bounds.{metric} must be ordered around 1"
            )
        if (
            lower < PITCHER_ONLY_RATIO_SAFETY_MIN
            or upper > PITCHER_ONLY_RATIO_SAFETY_MAX
        ):
            raise StarterProjectionError(
                f"pitcher-only ratio bounds.{metric} exceeds safety domain"
            )
        result[metric] = {"lower": lower, "upper": upper}
    return result


def _validate_live_count_ledger(
    counts: Mapping[str, float], name: str
) -> None:
    batters_faced = counts["batters_faced"]
    if batters_faced <= 0:
        raise StarterProjectionError(f"{name}.batters_faced must be positive")
    if counts["hits"] + counts["walks_hbp"] > batters_faced:
        raise StarterProjectionError(
            f"{name}.hits + {name}.walks_hbp cannot exceed "
            f"{name}.batters_faced"
        )
    if counts["home_runs"] > counts["hits"]:
        raise StarterProjectionError(f"{name}.home_runs cannot exceed {name}.hits")
    if counts["home_runs"] > counts["runs"]:
        raise StarterProjectionError(f"{name}.home_runs cannot exceed {name}.runs")
    if counts["runs"] > batters_faced:
        raise StarterProjectionError(
            f"{name}.runs cannot exceed {name}.batters_faced"
        )
    if counts["strikeouts"] > batters_faced:
        raise StarterProjectionError(
            f"{name}.strikeouts cannot exceed {name}.batters_faced"
        )
    if counts["outs"] > batters_faced:
        raise StarterProjectionError(
            f"{name}.outs cannot exceed {name}.batters_faced"
        )


def _live_positive_number(value: Any, name: str) -> float:
    number = _live_nonnegative_number(value, name)
    if number <= 0:
        raise StarterProjectionError(f"{name} must be positive")
    return number


def _live_nonnegative_number(value: Any, name: str) -> float:
    if type(value) not in (int, float):
        raise StarterProjectionError(f"{name} must be a finite nonnegative number")
    try:
        number = float(value)
    except OverflowError as error:
        raise StarterProjectionError(
            f"{name} must be a finite nonnegative number"
        ) from error
    if not math.isfinite(number) or number < 0:
        raise StarterProjectionError(f"{name} must be a finite nonnegative number")
    return number


def _live_nonnegative_integer(value: Any, name: str) -> int:
    if type(value) is not int or value < 0:
        raise StarterProjectionError(f"{name} must be a nonnegative integer")
    return value


def _live_rate(value: Any, name: str) -> float:
    rate = _live_nonnegative_number(value, name)
    if rate > 1:
        raise StarterProjectionError(f"{name} must be between 0 and 1")
    return rate


def _normalize_row(row: Mapping[str, Any] | Any, *, starter_index: int) -> dict[str, Any]:
    labels = _get(row, "labels")
    features = _get(row, "features")

    def value(*names: str, default: Any = None) -> Any:
        direct = _first(row, *names)
        if direct is not None:
            return direct
        if labels is not None:
            nested = _first(labels, *names)
            if nested is not None:
                return nested
        if features is not None:
            nested = _first(features, *names)
            if nested is not None:
                return nested
        return default

    starter_id = value("pitcher_id", "starter_id", "source_player_id", "player_id")
    starter_id = str(starter_id or f"starter-{starter_index}")
    role = _canonical_role(value("role", "starter_role", default="established_starter"))
    bf = _number(value("batters_faced", "bf", default=0.0))
    outs = _number(value("outs", default=0.0))
    hits = _number(value("hits", "h", default=0.0))
    walks = value("walks_hbp", "bb_hbp", "bb_plus_hbp", "walks_plus_hbp")
    if walks is None:
        walks = _number(value("walks", "bb", default=0.0)) + _number(
            value("hit_by_pitch", "hbp", default=0.0)
        )
    pitch_mix_opportunities = _number(
        value("pitch_mix_opportunities", "pitch_opportunities", default=0.0)
    )
    pitch_mix_quality = value("pitch_mix_quality", "pitch_mix_coverage_quality")
    if pitch_mix_quality is not None and pitch_mix_quality != "":
        pitch_mix_quality = _rate(pitch_mix_quality, 0.65)
    else:
        pitch_mix_quality = None
    rates = {
        "season_k_rate": _rate_or_derived(value("season_k_rate"), outs, bf, 0.22),
        "recent_k_rate": _rate_or_derived(value("recent_k_rate"), outs, bf, 0.22),
        "season_bb_rate": _rate_or_derived(value("season_bb_rate"), walks, bf, 0.09),
        "recent_bb_rate": _rate_or_derived(value("recent_bb_rate"), walks, bf, 0.09),
        "season_hr_rate": _rate_or_derived(value("season_hr_rate"), value("home_runs", "hr", default=0.0), bf, 0.035),
        "recent_hr_rate": _rate_or_derived(value("recent_hr_rate"), value("home_runs", "hr", default=0.0), bf, 0.035),
        "season_contact_rate": _rate_or_derived(value("season_contact_rate"), bf - outs, bf, 0.72),
        "recent_contact_rate": _rate_or_derived(value("recent_contact_rate"), bf - outs, bf, 0.72),
    }
    return {
        "starter_id": starter_id,
        "role": role,
        "appearances": max(1, int(_number(value("appearances", default=1)))),
        "outs": max(0.0, outs),
        "batters_faced": max(0.0, bf),
        "hits": max(0.0, hits),
        "walks_hbp": max(0.0, _number(walks)),
        "home_runs": max(0.0, _number(value("home_runs", "hr", default=0.0))),
        "strikeouts": max(0.0, _number(value("strikeouts", "so", "k", default=0.0))),
        "runs": max(0.0, _number(value("runs", "er", default=0.0))),
        "pitches": max(0.0, _number(value("pitches", "pitch_count", default=0.0))),
        "rest_days": max(0.0, _number(value("rest_days", default=5.0))),
        **rates,
        "pitch_mix_quality": pitch_mix_quality,
        "pitch_mix_opportunities": max(0, int(pitch_mix_opportunities)),
        "role_certainty": _rate(value("role_certainty"), _default_role_certainty(role)),
        "opponent_traffic": _rate(value("opponent_traffic"), 0.32),
        "opponent_damage": _rate(value("opponent_damage"), 0.36),
        "opponent_history_damage": _rate(value("history_damage_rate"), _rate(value("opponent_damage"), 0.36)),
        "opponent_history_opportunities": max(0, int(_number(value("opponent_history_opportunities", "history_opportunities", default=0)))),
        "tto_2": _rate(value("tto_2"), 0.08),
        "tto_3": _rate(value("tto_3"), 0.18),
    }


def _aggregate_profile(rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    result = dict(rows[0])
    result["appearances"] = sum(int(row["appearances"]) for row in rows)
    result["pitch_mix_opportunities"] = sum(int(row["pitch_mix_opportunities"]) for row in rows)
    for name in (
        "outs", "batters_faced", "hits", "walks_hbp", "home_runs", "strikeouts", "runs",
        "pitches", "rest_days", *_FEATURES,
    ):
        if name == "pitch_mix_quality":
            values = [row[name] for row in rows if row[name] is not None]
            result[name] = sum(values) / len(values) if values else None
        elif name not in {"pitch_mix_opportunities", "appearances"}:
            values = [row[name] for row in rows if row.get(name) is not None]
            if values:
                result[name] = sum(float(value) for value in values) / len(values)
    result["starter_id"] = rows[0]["starter_id"]
    result["role"] = rows[0]["role"]
    return result


def _group_by_starter(rows: Sequence[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        grouped[row["starter_id"]].append(row)
    return grouped


def _feature_vector(
    row: Mapping[str, Any],
    opponent: Mapping[str, Any],
    league: Mapping[str, float],
) -> np.ndarray:
    mix_quality = row.get("pitch_mix_quality")
    if mix_quality is None:
        mix_quality = league["pitch_mix_quality"]
    mix_opportunities = float(row.get("pitch_mix_opportunities", 0))
    coverage = min(1.0, mix_opportunities / 400.0)
    values = {
        "season_k_rate": row["season_k_rate"],
        "recent_k_rate": row["recent_k_rate"],
        "season_bb_rate": row["season_bb_rate"],
        "recent_bb_rate": row["recent_bb_rate"],
        "season_hr_rate": row["season_hr_rate"],
        "recent_hr_rate": row["recent_hr_rate"],
        "season_contact_rate": row["season_contact_rate"],
        "recent_contact_rate": row["recent_contact_rate"],
        "pitch_count_norm": min(1.5, row["pitches"] / 100.0),
        "rest_days_norm": min(2.0, row["rest_days"] / 5.0),
        "pitch_mix_quality": mix_quality,
        "pitch_mix_coverage": coverage,
        "role_certainty": row["role_certainty"],
        "opponent_traffic": opponent["traffic_rate"],
        "opponent_damage": opponent["damage_rate"],
        "opponent_history_damage": opponent["history_damage_rate"],
        "tto_2": row["tto_2"],
        "tto_3": row["tto_3"],
    }
    return np.array([1.0, *[float(values[name]) for name in _FEATURES]], dtype=float)


def _opponent_values(
    opponent: Mapping[str, Any] | None,
    league: Mapping[str, float],
) -> dict[str, float]:
    opponent = opponent or {}
    current_damage = _rate(opponent.get("damage_rate"), league["opponent_damage"])
    current_traffic = _rate(opponent.get("traffic_rate"), league["opponent_traffic"])
    history_damage = _rate(opponent.get("history_damage_rate"), current_damage)
    history_n = max(0, int(_number(opponent.get("history_opportunities"), 0)))
    shrunk_history = (history_n * history_damage + 40.0 * current_damage) / (history_n + 40.0)
    effective_damage = 0.75 * current_damage + 0.25 * shrunk_history
    return {
        "traffic_rate": current_traffic,
        "damage_rate": effective_damage,
        "history_damage_rate": shrunk_history,
    }


def _collapse_paths(
    *,
    expected_runs: float,
    expected_outs: float,
    expected_bf: float,
    expected_hits: float,
    expected_walks_hbp: float,
    expected_home_runs: float,
    expected_strikeouts: float,
    opponent: Mapping[str, float],
    component_hit_rate: float,
    component_walk_rate: float,
    component_hr_rate: float,
    component_k_rate: float,
) -> tuple[dict[str, float], float, float, float]:
    bf = max(1.0, expected_bf)
    hit_rate = max(expected_hits / bf, component_hit_rate)
    walk_rate = max(expected_walks_hbp / bf, component_walk_rate)
    hr_rate = max(expected_home_runs / bf, component_hr_rate)
    k_rate = max(expected_strikeouts / bf, component_k_rate)
    hit_signal = max(0.0, (hit_rate - 0.22) / 0.14) + max(0.0, (opponent["traffic_rate"] - 0.33) / 0.18)
    walk_signal = max(0.0, (walk_rate - 0.08) / 0.08)
    hr_signal = max(0.0, (hr_rate - 0.025) / 0.04) + max(0.0, (opponent["damage_rate"] - 0.40) / 0.15)
    mixed_signal = 2.5 * min(hit_signal, walk_signal, hr_signal)
    scores = [hit_signal, walk_signal, hr_signal, mixed_signal]
    weights = _softmax(scores)
    collapse_probability = _sigmoid((expected_runs - 2.8) * 1.15 + max(0.0, opponent["traffic_rate"] - 0.34) * 2.0)
    paths = {
        name: collapse_probability * weight
        for name, weight in zip(_MUTUALLY_EXCLUSIVE_COLLAPSE_PATHS, weights)
    }
    command_suppression = _sigmoid((0.10 - walk_rate) * 11.0 + ((k_rate - walk_rate) - 0.16) * 2.5)
    traffic_survivor = _sigmoid((expected_outs - 16.5) * 0.65 - (opponent["traffic_rate"] - 0.30) * 5.0 - expected_runs * 0.35)
    return paths, collapse_probability, command_suppression, traffic_survivor


def _fit_ridge(matrix: np.ndarray, values: Sequence[float], alpha: float) -> dict[str, float]:
    y = np.asarray(values, dtype=float)
    penalty = np.eye(matrix.shape[1], dtype=float) * alpha
    penalty[0, 0] = 0.0
    try:
        beta = np.linalg.solve(matrix.T @ matrix + penalty, matrix.T @ y)
    except np.linalg.LinAlgError:
        beta = np.linalg.pinv(matrix.T @ matrix + penalty) @ matrix.T @ y
    return {name: float(value) for name, value in zip(_COEFFICIENT_KEYS, beta)}


def _fit_logistic(matrix: np.ndarray, labels: Sequence[float], alpha: float) -> dict[str, float]:
    y = np.asarray(labels, dtype=float)
    beta = np.zeros(matrix.shape[1], dtype=float)
    penalty = np.eye(matrix.shape[1], dtype=float) * alpha
    penalty[0, 0] = 0.0
    for _ in range(60):
        probabilities = np.clip(_sigmoid_array(matrix @ beta), 1e-5, 1 - 1e-5)
        weights = probabilities * (1.0 - probabilities) + 1e-4
        hessian = matrix.T @ (weights[:, None] * matrix) + penalty
        gradient = matrix.T @ (probabilities - y) + penalty @ beta
        try:
            step = np.linalg.solve(hessian, gradient)
        except np.linalg.LinAlgError:
            step = np.linalg.pinv(hessian) @ gradient
        beta -= step
        if float(np.max(np.abs(step))) < 1e-7:
            break
    return {name: float(value) for name, value in zip(_COEFFICIENT_KEYS, beta)}


def _monotonic(values: Sequence[float]) -> tuple[float, float, float]:
    projected = np.maximum.accumulate(np.clip(np.asarray(values, dtype=float), 0.0, 1.0))
    return tuple(float(value) for value in projected)  # type: ignore[return-value]


def _softmax(values: Sequence[float]) -> tuple[float, ...]:
    shifted = np.asarray(values, dtype=float) - max(values, default=0.0)
    weights = np.exp(shifted)
    total = float(weights.sum())
    return tuple(float(value / total) for value in weights)


def _sigmoid(value: float) -> float:
    return float(1.0 / (1.0 + math.exp(-max(-35.0, min(35.0, value)))))


def _sigmoid_array(values: np.ndarray) -> np.ndarray:
    return np.array([_sigmoid(float(value)) for value in values], dtype=float)


def _dot(coefficients: Mapping[str, float], features: np.ndarray) -> float:
    return float(sum(coefficients[name] * value for name, value in zip(_COEFFICIENT_KEYS, features)))


def _canonical_role(value: Any) -> str:
    text = str(value or "unknown_starter").strip().lower().replace("-", "_")
    aliases = {
        "starter": "established_starter",
        "established": "established_starter",
        "swing": "swingman",
        "unknown": "unknown_starter",
    }
    return aliases.get(text, text if text in _ROLES else "unknown_starter")


def _get(row: Any, name: str) -> Any:
    if isinstance(row, Mapping):
        return row.get(name)
    return getattr(row, name, None)


def _first(row: Any, *names: str) -> Any:
    for name in names:
        value = _get(row, name)
        if value is not None:
            return value
    return None


def _number(value: Any, default: float = 0.0) -> float:
    if value is None or value == "":
        return float(default)
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"starter numeric value is invalid: {value!r}") from exc
    return result if math.isfinite(result) else float(default)


def _rate(value: Any, default: float) -> float:
    result = _number(value, default)
    return max(0.0, min(1.0, result))


def _rate_or_derived(value: Any, numerator: Any, denominator: Any, default: float) -> float:
    if value is not None and value != "":
        return _rate(value, default)
    den = _number(denominator)
    return _rate(_number(numerator) / den if den > 0 else None, default)


def _default_role_certainty(role: str) -> float:
    return {
        "established_starter": 0.90,
        "swingman": 0.65,
        "opener": 0.50,
        "unknown_starter": 0.35,
    }[role]


__all__ = [
    "COLLAPSE_PATHS",
    "PITCHER_ONLY_RATIO_SAFETY_MAX",
    "PITCHER_ONLY_RATIO_SAFETY_MIN",
    "StarterModel",
    "StarterProjection",
    "fit_starter_model",
    "load_starter_training",
    "project_starter",
]
