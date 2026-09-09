"""Strict adapter from fitted V2 artifacts to live empirical-Bayes priors."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import hashlib
import json
import math
from pathlib import Path
import re
from types import MappingProxyType
from typing import Any

from analysis_tools.model_v2.config import ModelConfig
from analysis_tools.model_v2.fit import LABEL_ALLOWLISTS
from analysis_tools.model_v2.starter import (
    PITCHER_ONLY_RATIO_SAFETY_MAX,
    PITCHER_ONLY_RATIO_SAFETY_MIN,
)
from analysis_tools.model_v2.training_data import _jsonable


_ESTIMATOR_FAMILIES = (
    "starter-appearance",
    "team-game-segment",
    "reliever-appearance",
    "bullpen-segment",
)
_NON_NUMERIC_LABELS = {
    "starter-appearance": frozenset(),
    "team-game-segment": frozenset({"re_observations"}),
    "reliever-appearance": frozenset({"role", "tier_evidence"}),
    "bullpen-segment": frozenset({"role_mixture", "leverage_band"}),
}
_LABEL_MEAN_TARGETS = {
    family: frozenset(LABEL_ALLOWLISTS[family]) - _NON_NUMERIC_LABELS[family]
    for family in _ESTIMATOR_FAMILIES
}
_SHA256 = re.compile(r"^sha256:[0-9a-f]{64}$")
_STARTER_RATIO_CONTRACT_FIELDS = frozenset(
    {
        "schema_version",
        "status",
        "method",
        "source_family",
        "source_features",
        "minimum_sample_size",
        "eligible_sample_size",
        "lower_quantile",
        "upper_quantile",
        "safety_domain",
        "reference_rates",
        "traffic",
        "damage",
    }
)
_STARTER_RATIO_SOURCE_FEATURES = [
    "prior_appearances",
    "prior_batters_faced",
    "prior_hits",
    "prior_walks_hbp",
    "prior_runs",
]
_STARTER_RATIO_MINIMUM_SAMPLE = 20
_STARTER_RATIO_MINIMUM_UNIQUE_PITCHERS = 5
_CURRENT_FIT_SCHEMA_VERSION = "1.1"
_LEGACY_FIT_SCHEMA_VERSION = "1.0"


class LivePriorError(ValueError):
    """Raised when fitted priors cannot be trusted by the live pipeline."""


@dataclass(frozen=True)
class FittedLivePriors:
    model_version: str
    feature_schema_hash: str
    parameter_hash: str
    fitted_artifact_hash: str
    response_prior_strength: float
    label_means: Mapping[str, Mapping[str, float]]
    pitcher_only_ratio_bounds: Mapping[str, Mapping[str, float]] | None = None
    pitcher_only_ratio_bounds_status: str = "legacy_neutral"
    pitcher_only_ratio_bounds_sample_size: int = 0
    pitcher_only_ratio_bounds_sample_counts: Mapping[str, int] = field(
        default_factory=dict
    )

    def __post_init__(self):
        strength = _positive_number(
            self.response_prior_strength, "response_prior_strength"
        )
        if not isinstance(self.label_means, Mapping):
            raise LivePriorError("label_means must be a mapping")
        frozen_families: dict[str, Mapping[str, float]] = {}
        for family, raw_means in self.label_means.items():
            if not isinstance(family, str) or not family:
                raise LivePriorError("label_means family keys must be strings")
            if not isinstance(raw_means, Mapping):
                raise LivePriorError(f"{family}.label_means must be a mapping")
            means: dict[str, float] = {}
            for target, value in raw_means.items():
                if not isinstance(target, str) or not target:
                    raise LivePriorError(
                        f"{family}.label_means keys must be strings"
                    )
                means[target] = _nonnegative_number(
                    value, f"{family}.label_means.{target}"
                )
            frozen_families[family] = MappingProxyType(means)
        status = self.pitcher_only_ratio_bounds_status
        if status not in {
            "fitted",
            "legacy_neutral",
            "unavailable_insufficient_sample",
        }:
            raise LivePriorError(
                "pitcher_only_ratio_bounds_status is invalid"
            )
        sample_size = self.pitcher_only_ratio_bounds_sample_size
        if type(sample_size) is not int or sample_size < 0:
            raise LivePriorError(
                "pitcher_only_ratio_bounds_sample_size must be a nonnegative integer"
            )
        sample_counts = self.pitcher_only_ratio_bounds_sample_counts
        if not isinstance(sample_counts, Mapping):
            raise LivePriorError(
                "pitcher_only_ratio_bounds_sample_counts must be a mapping"
            )
        frozen_sample_counts: dict[str, int] = {}
        for name, value in sample_counts.items():
            if (
                name not in {
                    "unique_game_team",
                    "unique_pitchers",
                    "traffic",
                    "damage",
                }
                or type(value) is not int
                or value < 0
            ):
                raise LivePriorError(
                    "pitcher_only_ratio_bounds_sample_counts are invalid"
                )
            frozen_sample_counts[name] = value
        if status == "fitted":
            bounds = _operational_ratio_bounds(self.pitcher_only_ratio_bounds)
            if bounds is None:
                raise LivePriorError(
                    "fitted pitcher-only ratio bounds must be present"
                )
            frozen_bounds = MappingProxyType(
                {
                    metric: MappingProxyType(dict(metric_bounds))
                    for metric, metric_bounds in bounds.items()
                }
            )
        else:
            if self.pitcher_only_ratio_bounds is not None:
                raise LivePriorError(
                    "unavailable pitcher-only ratio bounds must be neutral"
                )
            frozen_bounds = None
        object.__setattr__(self, "response_prior_strength", strength)
        object.__setattr__(
            self, "label_means", MappingProxyType(frozen_families)
        )
        object.__setattr__(self, "pitcher_only_ratio_bounds", frozen_bounds)
        object.__setattr__(
            self,
            "pitcher_only_ratio_bounds_sample_counts",
            MappingProxyType(frozen_sample_counts),
        )

    def posterior_count(
        self,
        family: str,
        target: str,
        observed_total: float,
        opportunities: float,
    ) -> float:
        observed = _nonnegative_number(observed_total, "observed_total")
        sample_size = _nonnegative_number(opportunities, "opportunities")
        try:
            prior = self.label_means[family][target]
        except (KeyError, TypeError) as error:
            raise LivePriorError(
                f"unknown fitted prior label: {family!r}/{target!r}"
            ) from error
        strength = self.response_prior_strength
        scale = max(sample_size, strength)
        try:
            normalized_denominator = sample_size / scale + strength / scale
            observed_component = observed / scale / normalized_denominator
            prior_component = (
                prior * (strength / scale) / normalized_denominator
            )
            posterior = math.fsum((observed_component, prior_component))
        except (ArithmeticError, TypeError, ValueError) as error:
            raise LivePriorError("posterior_count arithmetic failed") from error
        if not math.isfinite(posterior):
            raise LivePriorError("posterior_count result must be finite")
        return posterior

    def provenance(self) -> dict[str, str]:
        return {
            "model_version": self.model_version,
            "feature_schema_hash": self.feature_schema_hash,
            "parameter_hash": self.parameter_hash,
            "fitted_artifact_hash": self.fitted_artifact_hash,
            "pitcher_only_ratio_bounds_status": (
                self.pitcher_only_ratio_bounds_status
            ),
            "pitcher_only_ratio_bounds_sample_size": str(
                self.pitcher_only_ratio_bounds_sample_size
            ),
        }


def load_live_priors(path: str | Path, config: ModelConfig) -> FittedLivePriors:
    """Load fitted label means after validating the live prior contract."""

    try:
        artifact_bytes = Path(path).read_bytes()
    except (OSError, TypeError) as error:
        raise LivePriorError(f"invalid fitted artifact at {path}: {error}") from error
    priors, _payload = load_live_prior_snapshot(artifact_bytes, config)
    return priors


def load_live_prior_snapshot(
    artifact_bytes: bytes, config: ModelConfig
) -> tuple[FittedLivePriors, dict[str, Any]]:
    """Strictly parse one immutable fitted byte snapshot for live use."""

    if not isinstance(config, ModelConfig):
        raise LivePriorError("config must be a validated ModelConfig")
    if type(artifact_bytes) is not bytes:
        raise LivePriorError("fitted artifact snapshot must be immutable bytes")
    try:
        artifact = json.loads(
            artifact_bytes,
            parse_constant=lambda value: _reject_json_constant(value),
            object_pairs_hook=_mapping_without_duplicate_keys,
        )
    except (TypeError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise LivePriorError(f"invalid fitted artifact snapshot: {error}") from error

    root = _mapping(artifact, "artifact")
    model_version = _required_string(root, "model_version")
    feature_schema_hash = _required_hash(root, "feature_schema_hash")
    parameter_hash = _required_hash(root, "parameter_hash")

    parameters = _required_mapping(root, "parameters")
    computed_parameter_hash = _canonical_parameter_hash(parameters)
    if parameter_hash != computed_parameter_hash:
        raise LivePriorError(
            "parameter_hash does not match canonical fitted parameters"
        )
    fit_schema_version = _required_string(parameters, "fit_schema_version")
    if fit_schema_version not in {
        _LEGACY_FIT_SCHEMA_VERSION,
        _CURRENT_FIT_SCHEMA_VERSION,
    }:
        raise LivePriorError("fit_schema_version is unsupported")
    selected = _required_mapping(parameters, "selected_prior_strengths")
    strength = _positive_number(
        _required(selected, "empirical_bayes_k"),
        "parameters.selected_prior_strengths.empirical_bayes_k",
    )
    configured_strength = config.sample_prior.initial_response_strength
    if strength != configured_strength:
        raise LivePriorError(
            "fitted empirical_bayes_k does not match "
            "sample_prior.initial_response_strength"
        )

    estimators = _required_mapping(parameters, "estimators")
    label_means: dict[str, dict[str, float]] = {}
    for family in _ESTIMATOR_FAMILIES:
        estimator = _required_mapping(estimators, family)
        raw_means = _required_mapping(estimator, "label_means")
        actual_targets = set(raw_means)
        expected_targets = _LABEL_MEAN_TARGETS[family]
        if actual_targets != expected_targets:
            missing = sorted(expected_targets - actual_targets)
            unexpected = sorted(actual_targets - expected_targets)
            raise LivePriorError(
                f"{family}.label_means target mismatch: "
                f"missing={missing}, unexpected={unexpected}"
            )
        means: dict[str, float] = {}
        for target, value in raw_means.items():
            if not isinstance(target, str) or not target:
                raise LivePriorError(f"{family}.label_means keys must be strings")
            means[target] = _nonnegative_number(
                value, f"{family}.label_means.{target}"
            )
        label_means[family] = means

    if "starter_pitcher_ratio_bounds" in parameters:
        try:
            if fit_schema_version == _CURRENT_FIT_SCHEMA_VERSION:
                (
                    pitcher_only_ratio_bounds,
                    pitcher_only_ratio_bounds_status,
                    pitcher_only_ratio_bounds_sample_counts,
                ) = _parse_starter_ratio_contract_v2(
                    parameters["starter_pitcher_ratio_bounds"]
                )
                pitcher_only_ratio_bounds_sample_size = min(
                    pitcher_only_ratio_bounds_sample_counts["traffic"],
                    pitcher_only_ratio_bounds_sample_counts["damage"],
                )
            else:
                (
                    pitcher_only_ratio_bounds,
                    pitcher_only_ratio_bounds_status,
                    pitcher_only_ratio_bounds_sample_size,
                ) = _parse_starter_ratio_contract(
                    parameters["starter_pitcher_ratio_bounds"]
                )
                pitcher_only_ratio_bounds_sample_counts = {}
        except LivePriorError as error:
            raise LivePriorError(
                f"starter pitcher ratio bounds are invalid: {error}"
            ) from error
    else:
        if fit_schema_version != _LEGACY_FIT_SCHEMA_VERSION:
            raise LivePriorError(
                "fit schema 1.1 requires starter pitcher ratio bounds"
            )
        pitcher_only_ratio_bounds = None
        pitcher_only_ratio_bounds_status = "legacy_neutral"
        pitcher_only_ratio_bounds_sample_size = 0
        pitcher_only_ratio_bounds_sample_counts = {}

    fitted_artifact_hash = (
        "sha256:" + hashlib.sha256(artifact_bytes).hexdigest()
    )
    priors = FittedLivePriors(
        model_version=model_version,
        feature_schema_hash=feature_schema_hash,
        parameter_hash=parameter_hash,
        fitted_artifact_hash=fitted_artifact_hash,
        response_prior_strength=strength,
        label_means=label_means,
        pitcher_only_ratio_bounds=pitcher_only_ratio_bounds,
        pitcher_only_ratio_bounds_status=pitcher_only_ratio_bounds_status,
        pitcher_only_ratio_bounds_sample_size=(
            pitcher_only_ratio_bounds_sample_size
        ),
        pitcher_only_ratio_bounds_sample_counts=(
            pitcher_only_ratio_bounds_sample_counts
        ),
    )
    return priors, artifact


def _reject_json_constant(value: str):
    raise LivePriorError(f"non-finite JSON number is not allowed: {value}")


def _mapping_without_duplicate_keys(pairs):
    mapping = {}
    for key, value in pairs:
        if key in mapping:
            raise LivePriorError(f"duplicate JSON key: {key}")
        mapping[key] = value
    return mapping


def _canonical_parameter_hash(parameters: Mapping[str, Any]) -> str:
    try:
        canonical = json.dumps(
            _jsonable(parameters),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("utf-8")
    except (TypeError, ValueError, OverflowError) as error:
        raise LivePriorError("parameters are not canonically serializable") from error
    return "sha256:" + hashlib.sha256(canonical).hexdigest()


def _mapping(value: Any, name: str) -> Mapping[str, Any]:
    if not isinstance(value, dict):
        raise LivePriorError(f"{name} must be a mapping")
    return value


def _required(mapping: Mapping[str, Any], key: str) -> Any:
    try:
        return mapping[key]
    except KeyError as error:
        raise LivePriorError(f"missing fitted artifact field: {key}") from error


def _required_mapping(
    mapping: Mapping[str, Any], key: str
) -> Mapping[str, Any]:
    return _mapping(_required(mapping, key), key)


def _required_string(mapping: Mapping[str, Any], key: str) -> str:
    value = _required(mapping, key)
    if not isinstance(value, str) or not value:
        raise LivePriorError(f"{key} must be a non-empty string")
    return value


def _required_hash(mapping: Mapping[str, Any], key: str) -> str:
    value = _required_string(mapping, key)
    if _SHA256.fullmatch(value) is None:
        raise LivePriorError(f"{key} must be a lowercase sha256 hash")
    return value


def _number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise LivePriorError(f"{name} must be numeric")
    try:
        converted = float(value)
    except OverflowError as error:
        raise LivePriorError(f"{name} must be finite") from error
    if not math.isfinite(converted):
        raise LivePriorError(f"{name} must be finite")
    return converted


def _positive_number(value: Any, name: str) -> float:
    converted = _number(value, name)
    if converted <= 0:
        raise LivePriorError(f"{name} must be positive")
    return converted


def _nonnegative_number(value: Any, name: str) -> float:
    converted = _number(value, name)
    if converted < 0:
        raise LivePriorError(f"{name} must be nonnegative")
    return converted


def _parse_starter_ratio_contract(
    value: Any,
) -> tuple[dict[str, dict[str, float]] | None, str, int]:
    contract = _mapping(value, "starter_pitcher_ratio_bounds")
    if set(contract) != _STARTER_RATIO_CONTRACT_FIELDS:
        raise LivePriorError(
            "contract fields do not match the fitted schema"
        )
    if contract["schema_version"] != "starter-pitcher-ratio-bounds.v1":
        raise LivePriorError("schema_version is unsupported")
    if contract["method"] != "median-normalized-linear-quantile-v1":
        raise LivePriorError("method is unsupported")
    if contract["source_family"] != "starter-appearance":
        raise LivePriorError("source_family is invalid")
    if contract["source_features"] != _STARTER_RATIO_SOURCE_FEATURES:
        raise LivePriorError("source_features are invalid")
    if contract["minimum_sample_size"] != _STARTER_RATIO_MINIMUM_SAMPLE:
        raise LivePriorError("minimum_sample_size is invalid")
    sample_size = contract["eligible_sample_size"]
    if type(sample_size) is not int or sample_size < 0:
        raise LivePriorError("eligible_sample_size is invalid")
    if _number(contract["lower_quantile"], "lower_quantile") != 0.10:
        raise LivePriorError("lower_quantile is invalid")
    if _number(contract["upper_quantile"], "upper_quantile") != 0.90:
        raise LivePriorError("upper_quantile is invalid")
    safety = _mapping(contract["safety_domain"], "safety_domain")
    if set(safety) != {"lower", "upper"}:
        raise LivePriorError("safety_domain fields are invalid")
    if (
        _number(safety["lower"], "safety_domain.lower")
        != PITCHER_ONLY_RATIO_SAFETY_MIN
        or _number(safety["upper"], "safety_domain.upper")
        != PITCHER_ONLY_RATIO_SAFETY_MAX
    ):
        raise LivePriorError("safety_domain is invalid")

    status = contract["status"]
    if status == "fitted":
        if sample_size < _STARTER_RATIO_MINIMUM_SAMPLE:
            raise LivePriorError("fitted sample is below minimum")
        references = _mapping(contract["reference_rates"], "reference_rates")
        if set(references) != {"traffic", "damage"}:
            raise LivePriorError("reference_rates fields are invalid")
        _positive_number(references["traffic"], "reference_rates.traffic")
        _positive_number(references["damage"], "reference_rates.damage")
        bounds = _operational_ratio_bounds(
            {
                "traffic": contract["traffic"],
                "damage": contract["damage"],
            }
        )
        return bounds, status, sample_size
    if status == "unavailable_insufficient_sample":
        if sample_size >= _STARTER_RATIO_MINIMUM_SAMPLE:
            raise LivePriorError("unavailable sample meets minimum")
        if any(
            contract[name] is not None
            for name in ("reference_rates", "traffic", "damage")
        ):
            raise LivePriorError("unavailable bounds must be null")
        return None, status, sample_size
    raise LivePriorError("status is invalid")


def _operational_ratio_bounds(
    value: Any,
) -> dict[str, dict[str, float]] | None:
    if value is None:
        return None
    bounds = _mapping(value, "pitcher_only_ratio_bounds")
    if set(bounds) != {"traffic", "damage"}:
        raise LivePriorError("ratio metrics are invalid")
    result: dict[str, dict[str, float]] = {}
    for metric in ("traffic", "damage"):
        metric_bounds = _mapping(bounds[metric], metric)
        if set(metric_bounds) != {"lower", "upper"}:
            raise LivePriorError(f"{metric} fields are invalid")
        lower = _positive_number(metric_bounds["lower"], f"{metric}.lower")
        upper = _positive_number(metric_bounds["upper"], f"{metric}.upper")
        if lower > 1.0 or upper < 1.0 or lower > upper:
            raise LivePriorError(f"{metric} bounds must be ordered around 1")
        if (
            lower < PITCHER_ONLY_RATIO_SAFETY_MIN
            or upper > PITCHER_ONLY_RATIO_SAFETY_MAX
        ):
            raise LivePriorError(f"{metric} bounds exceed safety domain")
        result[metric] = {"lower": lower, "upper": upper}
    return result


def _parse_starter_ratio_contract_v2(
    value: Any,
) -> tuple[dict[str, dict[str, float]] | None, str, dict[str, int]]:
    contract = _mapping(value, "starter_pitcher_ratio_bounds")
    expected_fields = (
        _STARTER_RATIO_CONTRACT_FIELDS
        - {"minimum_sample_size", "eligible_sample_size"}
        | {"minimum_sample_sizes", "sample_counts"}
    )
    if set(contract) != expected_fields:
        raise LivePriorError("contract fields do not match the fitted schema")
    if contract["schema_version"] != "starter-pitcher-ratio-bounds.v2":
        raise LivePriorError("schema_version is unsupported")
    if contract["method"] != "median-normalized-linear-quantile-v1":
        raise LivePriorError("method is unsupported")
    if contract["source_family"] != "starter-appearance":
        raise LivePriorError("source_family is invalid")
    if contract["source_features"] != _STARTER_RATIO_SOURCE_FEATURES:
        raise LivePriorError("source_features are invalid")

    expected_minimums = {
        "unique_game_team": _STARTER_RATIO_MINIMUM_SAMPLE,
        "unique_pitchers": _STARTER_RATIO_MINIMUM_UNIQUE_PITCHERS,
        "traffic": _STARTER_RATIO_MINIMUM_SAMPLE,
        "damage": _STARTER_RATIO_MINIMUM_SAMPLE,
    }
    minimums = _mapping(contract["minimum_sample_sizes"], "minimum_sample_sizes")
    if dict(minimums) != expected_minimums:
        raise LivePriorError("minimum_sample_sizes are invalid")
    raw_counts = _mapping(contract["sample_counts"], "sample_counts")
    if set(raw_counts) != set(expected_minimums):
        raise LivePriorError("sample_counts fields are invalid")
    counts: dict[str, int] = {}
    for name, value in raw_counts.items():
        if type(value) is not int or value < 0:
            raise LivePriorError("sample_counts are invalid")
        counts[name] = value

    if _number(contract["lower_quantile"], "lower_quantile") != 0.10:
        raise LivePriorError("lower_quantile is invalid")
    if _number(contract["upper_quantile"], "upper_quantile") != 0.90:
        raise LivePriorError("upper_quantile is invalid")
    safety = _mapping(contract["safety_domain"], "safety_domain")
    if set(safety) != {"lower", "upper"}:
        raise LivePriorError("safety_domain fields are invalid")
    if (
        _number(safety["lower"], "safety_domain.lower")
        != PITCHER_ONLY_RATIO_SAFETY_MIN
        or _number(safety["upper"], "safety_domain.upper")
        != PITCHER_ONLY_RATIO_SAFETY_MAX
    ):
        raise LivePriorError("safety_domain is invalid")

    status = contract["status"]
    sufficient = all(
        counts[name] >= minimum
        for name, minimum in expected_minimums.items()
    )
    if status == "fitted":
        if not sufficient:
            raise LivePriorError("fitted samples are below minimum")
        references = _mapping(contract["reference_rates"], "reference_rates")
        if set(references) != {"traffic", "damage"}:
            raise LivePriorError("reference_rates fields are invalid")
        _positive_number(references["traffic"], "reference_rates.traffic")
        _positive_number(references["damage"], "reference_rates.damage")
        bounds = _operational_ratio_bounds(
            {
                "traffic": contract["traffic"],
                "damage": contract["damage"],
            }
        )
        return bounds, status, counts
    if status == "unavailable_insufficient_sample":
        if sufficient:
            raise LivePriorError("unavailable samples meet minimums")
        if any(
            contract[name] is not None
            for name in ("reference_rates", "traffic", "damage")
        ):
            raise LivePriorError("unavailable bounds must be null")
        return None, status, counts
    raise LivePriorError("status is invalid")


__all__ = [
    "FittedLivePriors",
    "LivePriorError",
    "load_live_prior_snapshot",
    "load_live_priors",
]
