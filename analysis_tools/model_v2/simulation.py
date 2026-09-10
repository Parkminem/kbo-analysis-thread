"""Deterministic joint score simulation for the KBO V2 model.

The simulator keeps the first-five graph upstream of late relief.  Each draw
uses the same starter-duration realization for both products, and the full
game is constructed by adding the late segment to that draw's first-five
score.

Direct payloads are validated structural inputs, not authenticated source
records. Live compilation binds calibrated offense evidence to source lineage;
the complete public baseball-input hash remains the external trust anchor.
"""

from collections.abc import Mapping
from dataclasses import dataclass
import hashlib
import json
import math
from types import MappingProxyType
from typing import Any

from .handoff_residual import HANDOFF_RUNTIME_PARAMETER_LIMITS


PERCENTILES = (10, 25, 50, 75, 90)
MINIMUM_DRAWS = 10_000
_MARKET_KEY_PARTS = ("market", "odds", "threshold", "payout", "price")
_META_KEYS = {
    "config",
    "draws",
    "interval_low",
    "interval_high",
    "model_version",
    "seed",
}
_FIRST_FIVE_LEGACY_RUNTIME_FIELDS = frozenset(
    {
        "schema_version",
        "status",
        "artifact_sha256",
        "effective_share",
        "source_quality_reason",
    }
)
_FIRST_FIVE_CALIBRATED_RUNTIME_FIELDS = frozenset(
    {
        *_FIRST_FIVE_LEGACY_RUNTIME_FIELDS,
        "calibration_confidence",
        "bootstrap_standard_error",
    }
)
_OFFENSE_LINEAGE_SCHEMA = "compiled-offense-lineage.v1"
_SHA256_PREFIX_LENGTH = 71
_MAX_DRAWS = 1_000_000
_MAX_EXPECTED_RUNS = HANDOFF_RUNTIME_PARAMETER_LIMITS[
    "residual_mean_delta_runs"
][1]
_MAX_MULTIPLIER = 4.0
_MAX_UNCERTAINTY = 5.0
_MAX_LATE_TAIL_SIGMA = 2.0
_MAX_INTERMEDIATE_RATE = 1_000_000.0
_MAX_LOGNORMAL_SIGMA = 1.0 + max(
    _MAX_LATE_TAIL_SIGMA,
    1.5 * HANDOFF_RUNTIME_PARAMETER_LIMITS["residual_sigma_delta"][1],
)


@dataclass(frozen=True)
class _SideInputs:
    team_id: str
    starter: Mapping[str, Any]
    offense: Mapping[str, Any]
    bullpen: Mapping[str, Any]


class _StableRandom:
    """Small hash-backed random stream whose sequence is stable across runs."""

    def __init__(self, material: str):
        self.material = material.encode("utf-8")
        self.counter = 0

    def uniform(self) -> float:
        digest = hashlib.sha256(
            self.material + b":" + str(self.counter).encode("ascii")
        ).digest()
        self.counter += 1
        value = int.from_bytes(digest[:8], "big") / 2**64
        return max(2**-53, min(1.0 - 2**-53, value))

    def normal(self) -> float:
        first = self.uniform()
        second = self.uniform()
        return math.sqrt(-2.0 * math.log(first)) * math.cos(2.0 * math.pi * second)

    def poisson(self, mean: float) -> int:
        mean = _validated_rate(mean, "simulation rate")
        if mean == 0.0:
            return 0
        if mean < 30.0:
            cutoff = math.exp(-mean)
            product = 1.0
            count = 0
            while product > cutoff:
                product *= self.uniform()
                count += 1
            return count - 1
        return max(0, int(round(mean + math.sqrt(mean) * self.normal())))


@dataclass(frozen=True)
class SimulationResult:
    """Mapping-compatible immutable simulation artifact."""

    payload: dict[str, Any]

    def __getitem__(self, key: str) -> Any:
        return self.payload[key]

    def __iter__(self):
        return iter(self.payload)

    def __len__(self) -> int:
        return len(self.payload)

    def __contains__(self, key: object) -> bool:
        return key in self.payload

    def keys(self):
        return self.payload.keys()

    def get(self, key: str, default: Any = None) -> Any:
        return self.payload.get(key, default)

    def to_dict(self) -> dict[str, Any]:
        return json.loads(json.dumps(self.payload))


def baseball_input_hash(payload: Mapping[str, Any]) -> str:
    """Hash baseball-only inputs, excluding all market and run metadata."""

    snapshot = _simulation_snapshot(payload)
    return _baseball_input_hash_from_snapshot(snapshot)


def _baseball_input_hash_from_snapshot(payload: Mapping[str, Any]) -> str:
    source = payload.get("baseball_input", payload)
    if not isinstance(source, Mapping):
        raise ValueError("baseball_input must be a mapping")
    filtered = _without_market_fields(source, root=True)
    encoded = _canonical_json(filtered).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _simulate_game(
    payload: Mapping[str, Any], *, include_evaluation_trace: bool
) -> SimulationResult:

    payload = _simulation_snapshot(payload)
    game_id = str(payload.get("game_id", "unknown-game"))
    model_version = str(payload.get("model_version", "unknown-model"))
    config = payload.get("config", {})
    if not isinstance(config, Mapping):
        raise ValueError("config must be a mapping")
    draws = config.get("draws", payload.get("draws", MINIMUM_DRAWS))
    if type(draws) is not int or draws > _MAX_DRAWS:
        raise ValueError("simulation draws must be a bounded integer")
    if draws < MINIMUM_DRAWS:
        raise ValueError(f"simulation requires at least {MINIMUM_DRAWS} draws")
    config_seed = config.get("seed", payload.get("seed", 0))
    if type(config_seed) is not int:
        raise ValueError("simulation seed must be an integer")
    input_hash = _baseball_input_hash_from_snapshot(payload)
    seed_material = f"{config_seed}|{game_id}|{model_version}|{input_hash}"
    joint_seed = stable_seed(config_seed, game_id, model_version, input_hash)
    baseball = payload.get("baseball_input", payload)
    if not isinstance(baseball, Mapping):
        raise ValueError("baseball_input must be a mapping")
    sides = _side_inputs(baseball)
    context = _context_inputs(baseball.get("context"))

    calibration_runtime = _first_five_runtime(baseball)
    _validate_simulation_numeric_contract(sides, context)
    if calibration_runtime["status"] == "calibrated":
        for side in ("home", "away"):
            _calibrated_full_lineup_expected_runs(
                sides[side].offense,
                side,
                sides[side].team_id,
            )
    duration_materials = {
        side: _stable_material(
            config_seed,
            game_id,
            model_version,
            "starter-duration|"
            + _canonical_json(_starter_duration_inputs(baseball, side)),
        )
        for side in ("home", "away")
    }
    first_five_base_materials = {
        side: _stable_material(
            config_seed,
            game_id,
            model_version,
            "first-five-base|"
            + _canonical_json(_first_five_inputs(baseball, side)),
        )
        for side in ("home", "away")
    }
    complete_first_five_materials = {
        side: _stable_material(
            config_seed,
            game_id,
            model_version,
            "first-five-complete|"
            + _canonical_json(_complete_first_five_inputs(baseball, side)),
        )
        for side in ("home", "away")
    }
    handoff_materials = {
        side: _stable_material(
            config_seed,
            game_id,
            model_version,
            "handoff|" + complete_first_five_materials[side],
        )
        for side in ("home", "away")
    }
    late_materials = {
        side: _stable_material(
            config_seed,
            game_id,
            model_version,
            "late|" + _canonical_json(_late_inputs(baseball, side)),
        )
        for side in ("home", "away")
    }
    first_home: list[int] = []
    first_away: list[int] = []
    full_home: list[int] = []
    full_away: list[int] = []
    draw_records: list[tuple[int, int, int, int]] = []
    bridge_draws = {"home": [], "away": []}
    late_draws = {"home": [], "away": []}

    for index in range(draws):
        durations = {
            side: _starter_duration(
                sides[side].starter,
                context["uncertainty"],
                _StableRandom(
                    f"{duration_materials[side]}:team:"
                    f"{sides[side].team_id}:{index}"
                ),
            )
            for side in ("home", "away")
        }
        first_scores = {}
        for offense_side in ("home", "away"):
            pitching_side = "away" if offense_side == "home" else "home"
            scorer = (
                _first_five_score_with_trace
                if include_evaluation_trace
                else _first_five_score
            )
            first_result = scorer(
                sides[offense_side],
                sides[pitching_side],
                durations[pitching_side],
                context,
                _first_five_share(calibration_runtime, offense_side),
                _StableRandom(
                    f"{first_five_base_materials[offense_side]}:first:team:"
                    f"{sides[offense_side].team_id}:{index}"
                ),
                _StableRandom(
                    f"{first_five_base_materials[offense_side]}:first-risk:team:"
                    f"{sides[offense_side].team_id}:{index}"
                ),
                _StableRandom(
                    f"{handoff_materials[offense_side]}:team:"
                    f"{sides[offense_side].team_id}:{index}"
                ),
            )
            if include_evaluation_trace:
                first_score, bridge = first_result
                bridge_draws[pitching_side].append(bridge)
            else:
                first_score = first_result
            first_scores[offense_side] = first_score
        late_scores = {}
        for offense_side in ("home", "away"):
            pitching_side = "away" if offense_side == "home" else "home"
            late_scores[offense_side] = _late_score(
                sides[offense_side],
                sides[pitching_side],
                durations[pitching_side],
                context,
                _StableRandom(
                    f"{late_materials[offense_side]}:team:"
                    f"{sides[offense_side].team_id}:{index}"
                ),
            )
            if include_evaluation_trace:
                late_draws[offense_side].append(late_scores[offense_side])
        full_scores = {
            side: first_scores[side] + late_scores[side]
            for side in ("home", "away")
        }
        first_home.append(first_scores["home"])
        first_away.append(first_scores["away"])
        full_home.append(full_scores["home"])
        full_away.append(full_scores["away"])
        draw_records.append(
            (
                first_scores["home"],
                first_scores["away"],
                full_scores["home"],
                full_scores["away"],
            )
        )

    first_five = _segment_summary(first_home, first_away, sides)
    full_game = _segment_summary(full_home, full_away, sides)
    winner_summary = _winner_summary(full_home, full_away, sides)
    margin_summary = _margin_summary(full_home, full_away)
    score_summary = {
        "home": _score_summary(full_home),
        "away": _score_summary(full_away),
        "full_game_total": _score_summary(
            [home + away for home, away in zip(full_home, full_away)]
        ),
        "first_five_total": _score_summary(
            [home + away for home, away in zip(first_home, first_away)]
        ),
    }
    score_summary["full_game_total"]["mean"] = (
        score_summary["home"]["mean"] + score_summary["away"]["mean"]
    )
    result = {
        "game_id": game_id,
        "model_version": model_version,
        "draw_count": draws,
        "seed": joint_seed,
        "seed_material": seed_material,
        "baseball_input_hash": input_hash,
        "first_five_calibration": calibration_runtime,
        "draw_hash": hashlib.sha256(
            _canonical_json(draw_records).encode("utf-8")
        ).hexdigest(),
        "percentiles": PERCENTILES,
        "first_five": first_five,
        "full_game": full_game,
        "winner_summary": winner_summary,
        "margin_summary": margin_summary,
        "score_summary": score_summary,
        "winner": winner_summary,
        "margin": margin_summary,
        "score": score_summary,
        "starter_sources": {
            side: {
                "starter_id": _text(sides[side].starter, "starter_id", "id", default="unknown"),
                "source": _text(
                    sides[side].starter,
                    "source",
                    "starter_source",
                    default="unknown",
                ),
            }
            for side in ("home", "away")
        },
        "bullpen_entry_bands": {
            side: _entry_band_summary(
                sides[side].starter,
                sides[side].bullpen,
            )
            for side in ("home", "away")
        },
    }
    if include_evaluation_trace:
        result["evaluation_trace"] = {
            "bridge": {
                side: _evaluation_bridge_summary(values)
                for side, values in bridge_draws.items()
            },
            "late_draws_sha256": "sha256:"
            + hashlib.sha256(
                _canonical_json(late_draws).encode("utf-8")
            ).hexdigest(),
        }
    return SimulationResult(result)


def simulate_game(payload: Mapping[str, Any]) -> SimulationResult:
    """Run one reproducible joint first-five/full-game simulation."""

    return _simulate_game(payload, include_evaluation_trace=False)


def simulate_game_evaluation_trace(payload: Mapping[str, Any]) -> SimulationResult:
    """Run the simulator and attach exact evaluation-only component draws."""

    return _simulate_game(payload, include_evaluation_trace=True)


def _evaluation_bridge_summary(values):
    return {
        "draw_count": len(values),
        "mean": sum(values) / len(values),
        "q90": _percentile(values, 90),
        "draws_sha256": "sha256:"
        + hashlib.sha256(_canonical_json(values).encode("utf-8")).hexdigest(),
        "draws": values,
    }


def run_simulation(payload: Mapping[str, Any]) -> SimulationResult:
    """Alias used by pipeline callers."""

    return simulate_game(payload)


simulate = simulate_game


def stable_seed(
    config_seed: int,
    game_id: str,
    model_version: str,
    baseball_hash: str,
) -> int:
    """Return the stable 64-bit seed for one immutable simulation snapshot."""

    material = f"{int(config_seed)}|{game_id}|{model_version}|{baseball_hash}"
    return int.from_bytes(hashlib.sha256(material.encode("utf-8")).digest()[:8], "big")


def _side_inputs(baseball: Mapping[str, Any]) -> dict[str, _SideInputs]:
    home_team = str(baseball.get("home_team", "HOME"))
    away_team = str(baseball.get("away_team", "AWAY"))
    bullpen = baseball.get("bullpen", {})
    if not isinstance(bullpen, Mapping):
        bullpen = {}
    return {
        "home": _SideInputs(
            home_team,
            _mapping(baseball.get("home_starter")),
            _mapping(baseball.get("home_offense")),
            _mapping(bullpen.get("home")),
        ),
        "away": _SideInputs(
            away_team,
            _mapping(baseball.get("away_starter")),
            _mapping(baseball.get("away_offense")),
            _mapping(bullpen.get("away")),
        ),
    }


def _context_inputs(raw: Any) -> dict[str, float]:
    context = _mapping(raw)
    return {
        "traffic_multiplier": _contract_number(
            context,
            ("traffic_multiplier", "traffic"),
            "context.traffic_multiplier",
            default=1.0,
            minimum=0.0,
            maximum=_MAX_MULTIPLIER,
            strictly_positive=True,
        ),
        "damage_multiplier": _contract_number(
            context,
            ("damage_multiplier", "damage", "run_multiplier"),
            "context.damage_multiplier",
            default=1.0,
            minimum=0.0,
            maximum=_MAX_MULTIPLIER,
            strictly_positive=True,
        ),
        "uncertainty": _contract_number(
            context,
            ("uncertainty",),
            "context.uncertainty",
            default=0.20,
            minimum=0.0,
            maximum=_MAX_UNCERTAINTY,
        ),
    }


def _starter_duration(
    starter: Mapping[str, Any], context_uncertainty: float, rng: _StableRandom
) -> float:
    expected = max(0.0, min(27.0, _number(starter, "expected_outs", "outs", default=15.0)))
    uncertainty = max(0.0, _number(starter, "uncertainty", default=0.10))
    sigma = 1.1 + 2.5 * _bounded_uncertainty_sigma(
        uncertainty + (0.8 / 2.5) * context_uncertainty
    )
    return max(0.0, min(27.0, expected + sigma * rng.normal()))


def _first_five_score(
    offense_side: _SideInputs,
    pitching_side: _SideInputs,
    starter_outs: float,
    context: Mapping[str, float],
    first_five_share: float,
    rng: _StableRandom,
    risk_rng: _StableRandom,
    handoff_rng: _StableRandom,
) -> int:
    return _first_five_score_with_trace(
        offense_side,
        pitching_side,
        starter_outs,
        context,
        first_five_share,
        rng,
        risk_rng,
        handoff_rng,
    )[0]


def _first_five_score_with_trace(
    offense_side: _SideInputs,
    pitching_side: _SideInputs,
    starter_outs: float,
    context: Mapping[str, float],
    first_five_share: float,
    rng: _StableRandom,
    risk_rng: _StableRandom,
    handoff_rng: _StableRandom,
) -> tuple[int, float]:
    offense = offense_side.offense
    starter = pitching_side.starter
    bridge_exposure = max(0.0, min(1.5, (15.0 - starter_outs) / 6.0))
    bridge_uncertainty = _number(
        pitching_side.bullpen, "uncertainty", default=0.12
    )
    existing_sigma = _bounded_uncertainty_sigma(
        bridge_uncertainty + 1.5 * context["uncertainty"]
    )
    handoff = _handoff_runtime_terms(
        pitching_side.bullpen,
        bridge_exposure,
        existing_sigma,
    )
    if "full_lineup_expected_runs" in offense:
        base = max(
            0.0,
            _number(offense, "full_lineup_expected_runs", default=0.0),
        ) * max(0.0, min(1.0, float(first_five_share)))
    else:
        base = _number(
            offense,
            "first_five_runs",
            "expected_first_five_runs",
            default=5.0
            * _number(offense, "traffic_mean", default=0.33)
            * (0.75 + _number(offense, "damage_mean", default=0.38)),
        )
    pitcher_traffic_ratio = _number(
        starter, "pitcher_only_traffic_ratio", default=1.0
    )
    pitcher_damage_ratio = _number(
        starter, "pitcher_only_damage_ratio", default=1.0
    )
    starter_pressure = 1.0 + 0.45 * max(0.0, 15.0 - starter_outs) / 15.0
    rate = base * context["traffic_multiplier"] * context["damage_multiplier"]
    rate *= starter_pressure * pitcher_traffic_ratio * pitcher_damage_ratio
    rate = _validated_rate(rate, "first-five rate", maximum=10_000.0)
    starter_uncertainty = _number(starter, "uncertainty", default=0.10)
    collapse_probability = max(
        0.0,
        min(1.0, _number(starter, "collapse_probability", default=0.0)),
    )
    offense_uncertainty = max(
        0.0,
        _number(offense, "uncertainty", default=0.0),
    )
    rate *= _mean_preserving_collapse_multiplier(
        collapse_probability,
        risk_rng,
    )
    rate = _mean_preserving_lognormal(
        rate,
        _bounded_uncertainty_sigma(
            0.10
            + starter_uncertainty
            + offense_uncertainty
            + 2.0 * context["uncertainty"]
        ),
        rng,
    )
    bridge = _mean_preserving_lognormal(
        handoff["noncluster_mean"],
        handoff["bridge_sigma"],
        rng,
    )
    if (
        handoff["cluster_probability"] > 0.0
        and handoff_rng.uniform() < handoff["cluster_probability"]
    ):
        bridge += handoff["cluster_increment"]
    return (
        rng.poisson(_validated_rate(rate + bridge, "first-five combined rate")),
        bridge,
    )


def _handoff_contract(bullpen: Mapping[str, Any]) -> dict[str, float]:
    raw = bullpen.get("handoff_cluster")
    if raw is None:
        return {name: 0.0 for name in (
            "residual_mean_delta_runs",
            "residual_sigma_delta",
            "residual_upper_tail_probability",
            "residual_cluster_increment_runs",
        )}
    if not isinstance(raw, Mapping):
        raise ValueError("bullpen handoff_cluster must be a mapping")
    limits = HANDOFF_RUNTIME_PARAMETER_LIMITS
    return {
        "residual_mean_delta_runs": _contract_number(
            raw,
            ("residual_mean_delta_runs",),
            "handoff.residual_mean_delta_runs",
            default=0.0,
            minimum=limits["residual_mean_delta_runs"][0],
            maximum=limits["residual_mean_delta_runs"][1],
        ),
        "residual_sigma_delta": _contract_number(
            raw,
            ("residual_sigma_delta",),
            "handoff.residual_sigma_delta",
            default=0.0,
            minimum=limits["residual_sigma_delta"][0],
            maximum=limits["residual_sigma_delta"][1],
        ),
        "residual_upper_tail_probability": _contract_number(
            raw,
            ("residual_upper_tail_probability",),
            "handoff.residual_upper_tail_probability",
            default=0.0,
            minimum=limits["residual_upper_tail_probability"][0],
            maximum=limits["residual_upper_tail_probability"][1],
        ),
        "residual_cluster_increment_runs": _contract_number(
            raw,
            ("residual_cluster_increment_runs",),
            "handoff.residual_cluster_increment_runs",
            default=0.0,
            minimum=limits["residual_cluster_increment_runs"][0],
            maximum=limits["residual_cluster_increment_runs"][1],
        ),
    }


def _handoff_runtime_terms(
    bullpen: Mapping[str, Any], exposure: float, existing_sigma: float
) -> dict[str, float]:
    handoff = _handoff_contract(bullpen)
    existing_bridge = _number(
        bullpen, "bridge_runs", "bridge_mean", default=0.55
    )
    bridge_mean = max(
        0.0,
        (existing_bridge + handoff["residual_mean_delta_runs"]) * exposure,
    )
    bridge_sigma = existing_sigma + handoff["residual_sigma_delta"] * exposure
    cluster_probability = handoff["residual_upper_tail_probability"] * min(
        1.0, exposure
    )
    cluster_increment = handoff["residual_cluster_increment_runs"] * exposure
    noncluster_mean = bridge_mean - cluster_probability * cluster_increment
    if noncluster_mean < 0.0:
        raise ValueError("handoff noncluster_mean must be nonnegative")
    return {
        "bridge_mean": bridge_mean,
        "bridge_sigma": bridge_sigma,
        "cluster_probability": cluster_probability,
        "cluster_increment": cluster_increment,
        "noncluster_mean": noncluster_mean,
    }


def _validate_handoff_centering(bullpen: Mapping[str, Any]) -> None:
    for exposure in (0.0, 1.0, 1.5):
        _handoff_runtime_terms(bullpen, exposure, 0.0)


def _late_score(
    offense_side: _SideInputs,
    pitching_side: _SideInputs,
    starter_outs: float,
    context: Mapping[str, float],
    rng: _StableRandom,
) -> int:
    bullpen = pitching_side.bullpen
    late = _number(bullpen, "late_runs", "late_mean", default=1.0)
    late_exposure = max(0.0, min(1.75, (27.0 - starter_outs) / 12.0))
    offense_damage = _number(offense_side.offense, "damage_mean", default=0.38)
    offense_traffic = _number(offense_side.offense, "traffic_mean", default=0.33)
    offense_pressure = 1.0 + 0.45 * (offense_damage - 0.38) + 0.25 * (offense_traffic - 0.33)
    rate = late * late_exposure * offense_pressure * context["traffic_multiplier"]
    rate *= context["damage_multiplier"]
    rate = _validated_rate(rate, "late rate", maximum=10_000.0)
    uncertainty = _number(bullpen, "uncertainty", default=0.12)
    late_tail_sigma = max(
        0.0, _number(bullpen, "late_tail_sigma", default=0.0)
    )
    base_sigma = _bounded_uncertainty_sigma(
        uncertainty + 1.5 * context["uncertainty"]
    )
    sigma = base_sigma + late_tail_sigma
    if not math.isfinite(sigma):
        sigma = base_sigma
    return rng.poisson(
        _mean_preserving_lognormal(
            rate,
            sigma,
            rng,
        )
    )


def _segment_summary(
    home: list[int], away: list[int], sides: Mapping[str, _SideInputs]
) -> dict[str, Any]:
    home_id = sides["home"].team_id
    away_id = sides["away"].team_id
    return {
        "home_team": home_id,
        "away_team": away_id,
        "home": _score_summary(home),
        "away": _score_summary(away),
        "total": _score_summary([left + right for left, right in zip(home, away)]),
        "home_win_probability": _probability(home, away, lambda left, right: left > right),
        "away_win_probability": _probability(home, away, lambda left, right: left < right),
        "tie_probability": _probability(home, away, lambda left, right: left == right),
    }


def _winner_summary(
    home: list[int], away: list[int], sides: Mapping[str, _SideInputs]
) -> dict[str, Any]:
    home_probability = _probability(home, away, lambda left, right: left > right)
    away_probability = _probability(home, away, lambda left, right: left < right)
    tie_probability = _probability(home, away, lambda left, right: left == right)
    probabilities = {
        sides["home"].team_id: home_probability,
        sides["away"].team_id: away_probability,
        "tie": tie_probability,
    }
    return {
        "home_team": sides["home"].team_id,
        "away_team": sides["away"].team_id,
        "home_win_probability": home_probability,
        "away_win_probability": away_probability,
        "tie_probability": tie_probability,
        "most_likely": max(probabilities, key=probabilities.get),
    }


def _margin_summary(home: list[int], away: list[int]) -> dict[str, Any]:
    margins = [left - right for left, right in zip(home, away)]
    median_abs = _percentile([abs(value) for value in margins], 50)
    return {
        "mean": _round(sum(margins) / len(margins)),
        "percentiles": _percentile_map(margins),
        "home_win_by_2_plus_probability": _probability(home, away, lambda left, right: left - right >= 2),
        "away_win_by_2_plus_probability": _probability(home, away, lambda left, right: right - left >= 2),
        "median_absolute_margin": median_abs,
        "class": "separation" if median_abs >= 3.0 else "close",
    }


def _score_summary(values: list[int]) -> dict[str, Any]:
    mean = sum(values) / len(values)
    variance = sum((value - mean) ** 2 for value in values) / len(values)
    result = {"mean": _round(mean), "stddev": _round(math.sqrt(variance))}
    result.update(_percentile_map(values))
    return result


def _percentile_map(values: list[int]) -> dict[str, float]:
    return {f"p{percentile}": _percentile(values, percentile) for percentile in PERCENTILES}


def _percentile(values: list[int], percentile: int) -> float:
    ordered = sorted(values)
    position = (len(ordered) - 1) * percentile / 100.0
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return float(ordered[lower])
    fraction = position - lower
    return _round(ordered[lower] + fraction * (ordered[upper] - ordered[lower]))


def _probability(
    left: list[int], right: list[int], predicate: Any
) -> float:
    return _round(sum(predicate(one, two) for one, two in zip(left, right)) / len(left))


def _entry_band_summary(
    starter: Mapping[str, Any], bullpen: Mapping[str, Any]
) -> dict[str, Any]:
    expected_outs = _number(starter, "expected_outs", "outs", default=15.0)
    entry_inning = math.floor(expected_outs / 3.0) + 1
    if expected_outs >= 27.0:
        most_likely = "none"
    elif entry_inning <= 5:
        most_likely = "early"
    elif entry_inning <= 7:
        most_likely = "normal"
    else:
        most_likely = "late"
    return {
        "input": _text(bullpen, "entry_band", "entry", default="unknown"),
        "most_likely": most_likely,
        "expected_inning": entry_inning,
    }


def _mean_preserving_lognormal(mean: float, sigma: float, rng: _StableRandom) -> float:
    mean = _validated_rate(mean, "lognormal mean", maximum=10_000.0)
    if mean == 0.0:
        return 0.0
    sigma = _bounded_number(
        sigma,
        "lognormal sigma",
        minimum=0.0,
        maximum=_MAX_LOGNORMAL_SIGMA,
    )
    try:
        result = mean * math.exp(
            -0.5 * sigma * sigma + sigma * rng.normal()
        )
    except (OverflowError, ValueError) as error:
        raise ValueError("lognormal rate is outside the safety domain") from error
    return _validated_rate(result, "lognormal rate")


def _mean_preserving_collapse_multiplier(
    probability: float,
    rng: _StableRandom,
) -> float:
    probability = max(0.0, min(1.0, float(probability)))
    if probability == 0.0:
        return 1.0
    if rng.uniform() < probability:
        return 2.0 - probability
    return 1.0 - probability


def _bounded_uncertainty_sigma(raw: float) -> float:
    raw = max(0.0, float(raw))
    return math.tanh(raw)


def _first_five_runtime(baseball: Mapping[str, Any]) -> dict[str, Any]:
    raw = baseball.get("first_five_calibration")
    if raw is None:
        return {
            "schema_version": "first-five-calibration-runtime.v1",
            "status": "legacy_uncalibrated",
            "artifact_sha256": None,
            "effective_share": 5.0 / 9.0,
            "source_quality_reason": "first_five_calibration_artifact_unavailable",
        }
    if not isinstance(raw, Mapping):
        raise ValueError("first_five_calibration runtime must be a mapping")
    runtime = json.loads(_canonical_json(raw))
    status = runtime.get("status")
    if runtime.get("schema_version") != "first-five-calibration-runtime.v1":
        raise ValueError("first_five_calibration runtime schema is invalid")
    if status == "legacy_uncalibrated":
        if set(runtime) != _FIRST_FIVE_LEGACY_RUNTIME_FIELDS:
            raise ValueError("legacy first-five runtime fields are invalid")
        share = runtime.get("effective_share")
        if (
            type(share) not in (int, float)
            or not math.isfinite(float(share))
            or float(share) != 5.0 / 9.0
            or runtime.get("artifact_sha256") is not None
            or runtime.get("source_quality_reason")
            != "first_five_calibration_artifact_unavailable"
        ):
            raise ValueError("legacy first-five calibration runtime is invalid")
    elif status == "calibrated":
        if set(runtime) != _FIRST_FIVE_CALIBRATED_RUNTIME_FIELDS:
            raise ValueError("calibrated first-five runtime fields are invalid")
        shares = runtime.get("effective_share")
        if not isinstance(shares, Mapping) or set(shares) != {"home", "away"}:
            raise ValueError("calibrated first-five shares are invalid")
        for share in shares.values():
            if (
                type(share) not in (int, float)
                or not math.isfinite(float(share))
                or not 0.0 <= float(share) <= 1.0
            ):
                raise ValueError("calibrated first-five share is invalid")
        artifact_hash = runtime.get("artifact_sha256")
        confidence = runtime.get("calibration_confidence")
        standard_error = runtime.get("bootstrap_standard_error")
        if (
            type(artifact_hash) is not str
            or len(artifact_hash) != 71
            or not artifact_hash.startswith("sha256:")
            or any(
                character not in "0123456789abcdef"
                for character in artifact_hash[7:]
            )
            or type(confidence) not in (int, float)
            or not math.isfinite(float(confidence))
            or not 0.0 <= float(confidence) <= 1.0
            or type(standard_error) not in (int, float)
            or not math.isfinite(float(standard_error))
            or float(standard_error) < 0.0
            or runtime.get("source_quality_reason") is not None
        ):
            raise ValueError("calibrated first-five runtime evidence is invalid")
    else:
        raise ValueError("first_five_calibration runtime status is invalid")
    return runtime


def _first_five_share(runtime: Mapping[str, Any], side: str) -> float:
    value = runtime["effective_share"]
    if isinstance(value, Mapping):
        value = value[side]
    return float(value)


def _calibrated_full_lineup_expected_runs(
    offense: Mapping[str, Any], side: str, team_id: str
) -> float:
    value = offense.get("full_lineup_expected_runs")
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(float(value))
        or float(value) < 0.0
    ):
        raise ValueError(
            f"calibrated first-five {side} offense input is invalid"
        )
    validate_compiled_offense_lineage(offense, team_id, side=side)
    return float(value)


def _selected(mapping: Any, names: tuple[str, ...]) -> dict[str, Any]:
    source = _mapping(mapping)
    return {name: source[name] for name in names if name in source}


def _starter_duration_inputs(
    baseball: Mapping[str, Any], pitching_side: str
) -> dict[str, Any]:
    starter = baseball.get(f"{pitching_side}_starter")
    return {
        "pitching_team": baseball.get(f"{pitching_side}_team"),
        "starter": _selected(
            starter,
            ("starter_id", "expected_outs", "outs", "uncertainty"),
        ),
        "context": _selected(baseball.get("context"), ("uncertainty",)),
    }


def _first_five_offense_inputs(value: Any) -> dict[str, Any]:
    offense = _mapping(value)
    if "full_lineup_expected_runs" in offense:
        return _selected(
            offense,
            (
                "full_lineup_expected_runs",
                "full_lineup_expected_runs_lineage",
                "uncertainty",
            ),
        )
    return _selected(
        offense,
        (
            "first_five_runs",
            "expected_first_five_runs",
            "traffic_mean",
            "damage_mean",
            "uncertainty",
        ),
    )


def _side_first_five_calibration(value: Any, side: str) -> Any:
    calibration = _mapping(value)
    if not calibration:
        return None
    result = dict(calibration)
    shares = calibration.get("effective_share")
    if isinstance(shares, Mapping):
        result["effective_share"] = shares.get(side)
    return result


def _first_five_inputs(
    baseball: Mapping[str, Any], offense_side: str
) -> dict[str, Any]:
    bullpen = _mapping(baseball.get("bullpen"))
    pitching_side = "away" if offense_side == "home" else "home"
    return {
        "scoring_team": baseball.get(f"{offense_side}_team"),
        "pitching_team": baseball.get(f"{pitching_side}_team"),
        "opposing_starter": _selected(
            baseball.get(f"{pitching_side}_starter"),
            (
                "starter_id",
                "uncertainty",
                "collapse_probability",
                "pitcher_only_traffic_ratio",
                "pitcher_only_damage_ratio",
            ),
        ),
        "scoring_offense": _first_five_offense_inputs(
            baseball.get(f"{offense_side}_offense")
        ),
        "opposing_bullpen": _selected(
            bullpen.get(pitching_side),
            ("bridge_runs", "bridge_mean", "uncertainty"),
        ),
        "context": _selected(
            baseball.get("context"),
            ("traffic_multiplier", "damage_multiplier", "uncertainty"),
        ),
        "first_five_calibration": _side_first_five_calibration(
            baseball.get("first_five_calibration"), offense_side
        ),
    }


def _complete_first_five_inputs(
    baseball: Mapping[str, Any], offense_side: str
) -> dict[str, Any]:
    result = _first_five_inputs(baseball, offense_side)
    bullpen = _mapping(baseball.get("bullpen"))
    pitching_side = "away" if offense_side == "home" else "home"
    result["handoff"] = _mapping(baseball.get("handoff")).get(offense_side)
    result["bullpen_handoff"] = _mapping(bullpen.get(pitching_side)).get(
        "handoff_cluster"
    )
    return result


def _late_inputs(
    baseball: Mapping[str, Any], offense_side: str
) -> dict[str, Any]:
    bullpen = _mapping(baseball.get("bullpen"))
    pitching_side = "away" if offense_side == "home" else "home"
    return {
        "scoring_team": baseball.get(f"{offense_side}_team"),
        "pitching_team": baseball.get(f"{pitching_side}_team"),
        "opposing_starter": _selected(
            baseball.get(f"{pitching_side}_starter"),
            ("starter_id", "expected_outs", "outs", "uncertainty"),
        ),
        "scoring_offense": _selected(
            baseball.get(f"{offense_side}_offense"),
            ("traffic_mean", "damage_mean"),
        ),
        "opposing_bullpen": _selected(
            bullpen.get(pitching_side),
            (
                "late_runs",
                "late_mean",
                "uncertainty",
                "late_tail_risk",
                "late_tail_sigma",
            ),
        ),
        "context": _selected(
            baseball.get("context"),
            ("traffic_multiplier", "damage_multiplier", "uncertainty"),
        ),
    }


def build_compiled_offense_lineage(
    offense: Mapping[str, Any],
    team_id: str,
    sources: Any,
    fitted_artifact_hash: str,
) -> dict[str, Any]:
    """Bind compiled offense evidence to deterministic structural lineage."""

    if type(team_id) is not str or not team_id:
        raise ValueError("compiled offense lineage team_id is invalid")
    normalized_sources = _normalized_lineage_sources(sources)
    if not _valid_sha256(fitted_artifact_hash):
        raise ValueError("compiled offense lineage fitted hash is invalid")
    lineage = {
        "schema_version": _OFFENSE_LINEAGE_SCHEMA,
        "team_id": team_id,
        "sources": normalized_sources,
        "fitted_artifact_hash": fitted_artifact_hash,
    }
    try:
        material = _offense_lineage_material(offense, lineage)
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("compiled offense lineage evidence is invalid") from error
    lineage["digest"] = "sha256:" + hashlib.sha256(
        _canonical_json(material).encode("utf-8")
    ).hexdigest()
    return lineage


def validate_compiled_offense_lineage(
    offense: Mapping[str, Any], team_id: str, *, side: str
) -> None:
    raw = offense.get("full_lineup_expected_runs_lineage")
    if not isinstance(raw, Mapping) or set(raw) != {
        "schema_version",
        "team_id",
        "sources",
        "fitted_artifact_hash",
        "digest",
    }:
        raise ValueError(
            f"calibrated first-five {side} offense input is invalid"
        )
    if raw.get("schema_version") != _OFFENSE_LINEAGE_SCHEMA:
        raise ValueError(
            f"calibrated first-five {side} offense input is invalid"
        )
    if raw.get("team_id") != team_id:
        raise ValueError(
            f"calibrated first-five {side} offense input is invalid"
        )
    try:
        normalized_sources = _normalized_lineage_sources(raw.get("sources"))
    except ValueError as error:
        raise ValueError(
            f"calibrated first-five {side} offense input is invalid"
        ) from error
    fitted_hash = raw.get("fitted_artifact_hash")
    digest = raw.get("digest")
    if not _valid_sha256(fitted_hash) or not _valid_sha256(digest):
        raise ValueError(
            f"calibrated first-five {side} offense input is invalid"
        )
    lineage = {
        "schema_version": _OFFENSE_LINEAGE_SCHEMA,
        "team_id": team_id,
        "sources": normalized_sources,
        "fitted_artifact_hash": fitted_hash,
    }
    try:
        material = _offense_lineage_material(offense, lineage)
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError(
            f"calibrated first-five {side} offense input is invalid"
        ) from error
    expected = "sha256:" + hashlib.sha256(
        _canonical_json(material).encode("utf-8")
    ).hexdigest()
    if digest != expected:
        raise ValueError(
            f"calibrated first-five {side} offense lineage mismatch"
        )


def _offense_lineage_material(
    offense: Mapping[str, Any], lineage: Mapping[str, Any]
) -> dict[str, Any]:
    return {
        **dict(lineage),
        "offense_evidence": {
            name: offense[name]
            for name in (
                "full_lineup_expected_runs",
                "traffic_mean",
                "damage_mean",
                "conversion_mean",
            )
        },
    }


def _normalized_lineage_sources(value: Any) -> list[dict[str, str]]:
    if type(value) not in (list, tuple) or not value:
        raise ValueError("compiled offense lineage sources are invalid")
    result: list[dict[str, str]] = []
    for source in value:
        if not isinstance(source, Mapping) or set(source) != {
            "source_id",
            "sha256",
        }:
            raise ValueError("compiled offense lineage source is invalid")
        source_id = source.get("source_id")
        source_hash = source.get("sha256")
        if type(source_id) is not str or not source_id or not _valid_sha256(
            source_hash
        ):
            raise ValueError("compiled offense lineage source is invalid")
        result.append({"source_id": source_id, "sha256": source_hash})
    result.sort(key=lambda item: (item["source_id"], item["sha256"]))
    if len({item["source_id"] for item in result}) != len(result):
        raise ValueError("compiled offense lineage source IDs must be unique")
    return result


def _valid_sha256(value: Any) -> bool:
    return (
        type(value) is str
        and len(value) == _SHA256_PREFIX_LENGTH
        and value.startswith("sha256:")
        and all(character in "0123456789abcdef" for character in value[7:])
    )


def _validate_simulation_numeric_contract(
    sides: Mapping[str, _SideInputs], context: Mapping[str, float]
) -> None:
    for name in ("traffic_multiplier", "damage_multiplier"):
        _bounded_number(
            context[name],
            f"context.{name}",
            minimum=0.0,
            maximum=_MAX_MULTIPLIER,
            strictly_positive=True,
        )
    _bounded_number(
        context["uncertainty"],
        "context.uncertainty",
        minimum=0.0,
        maximum=_MAX_UNCERTAINTY,
    )
    for side, inputs in sides.items():
        offense = inputs.offense
        starter = inputs.starter
        bullpen = inputs.bullpen
        for field in ("traffic_mean", "damage_mean", "conversion_mean"):
            _contract_number(
                offense,
                (field,),
                f"{side}_offense.{field}",
                default=0.0,
                minimum=0.0,
                maximum=1.0,
            )
        _contract_number(
            offense,
            ("full_lineup_expected_runs",),
            f"{side}_offense.full_lineup_expected_runs",
            default=0.0,
            minimum=0.0,
            maximum=_MAX_EXPECTED_RUNS,
        )
        _contract_number(
            offense,
            ("first_five_runs", "expected_first_five_runs"),
            f"{side}_offense.first_five_runs",
            default=0.0,
            minimum=0.0,
            maximum=_MAX_EXPECTED_RUNS,
        )
        _contract_number(
            offense,
            ("uncertainty",),
            f"{side}_offense.uncertainty",
            default=0.0,
            minimum=0.0,
            maximum=_MAX_UNCERTAINTY,
        )
        _contract_number(
            starter,
            ("expected_outs", "outs"),
            f"{side}_starter.expected_outs",
            default=15.0,
            minimum=0.0,
            maximum=27.0,
        )
        _contract_number(
            starter,
            ("uncertainty",),
            f"{side}_starter.uncertainty",
            default=0.10,
            minimum=0.0,
            maximum=_MAX_UNCERTAINTY,
        )
        _contract_number(
            starter,
            ("collapse_probability",),
            f"{side}_starter.collapse_probability",
            default=0.0,
            minimum=0.0,
            maximum=1.0,
        )
        for field in (
            "pitcher_only_traffic_ratio",
            "pitcher_only_damage_ratio",
        ):
            _contract_number(
                starter,
                (field,),
                f"{side}_starter.{field}",
                default=1.0,
                minimum=0.0,
                maximum=_MAX_MULTIPLIER,
                strictly_positive=True,
            )
        for fields, label, maximum in (
            (("bridge_runs", "bridge_mean"), "bridge_runs", _MAX_EXPECTED_RUNS),
            (("late_runs", "late_mean"), "late_runs", _MAX_EXPECTED_RUNS),
            (("uncertainty",), "uncertainty", _MAX_UNCERTAINTY),
            (("late_tail_risk",), "late_tail_risk", 1.0),
            (("late_tail_sigma",), "late_tail_sigma", _MAX_LATE_TAIL_SIGMA),
        ):
            _contract_number(
                bullpen,
                fields,
                f"bullpen.{side}.{label}",
                default=0.0,
                minimum=0.0,
                maximum=maximum,
            )
        _handoff_contract(bullpen)
        _validate_handoff_centering(bullpen)


def _contract_number(
    mapping: Mapping[str, Any],
    keys: tuple[str, ...],
    label: str,
    *,
    default: float,
    minimum: float,
    maximum: float,
    strictly_positive: bool = False,
) -> float:
    for key in keys:
        if key in mapping:
            return _bounded_number(
                mapping[key],
                label,
                minimum=minimum,
                maximum=maximum,
                strictly_positive=strictly_positive,
            )
    return float(default)


def _bounded_number(
    value: Any,
    label: str,
    *,
    minimum: float,
    maximum: float,
    strictly_positive: bool = False,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be numeric")
    try:
        converted = float(value)
    except (OverflowError, TypeError, ValueError) as error:
        raise ValueError(f"{label} must be numeric within the safety domain") from error
    lower_invalid = converted <= minimum if strictly_positive else converted < minimum
    if not math.isfinite(converted) or lower_invalid or converted > maximum:
        qualifier = "positive and " if strictly_positive else ""
        raise ValueError(
            f"{label} must be {qualifier}between {minimum} and {maximum}"
        )
    return converted


def _validated_rate(
    value: Any, label: str, *, maximum: float = _MAX_INTERMEDIATE_RATE
) -> float:
    try:
        return _bounded_number(
            value,
            label,
            minimum=0.0,
            maximum=maximum,
        )
    except (OverflowError, TypeError, ValueError) as error:
        raise ValueError(f"{label} is outside the safety domain") from error


def _without_late_bullpen(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            key: _without_late_bullpen(item)
            for key, item in value.items()
            if str(key).lower()
            not in {
                "late_runs",
                "late_mean",
                "late_quality",
                "late_relief",
                "late_tail_risk",
                "late_tail_sigma",
            }
        }
    if isinstance(value, list):
        return [_without_late_bullpen(item) for item in value]
    return value


def _without_market_fields(value: Any, *, root: bool = False) -> Any:
    if isinstance(value, Mapping):
        result = {}
        for key, item in value.items():
            normalized = str(key).strip().lower().replace("-", "_")
            if normalized in _META_KEYS:
                continue
            if any(part in normalized for part in _MARKET_KEY_PARTS):
                continue
            result[str(key)] = _without_market_fields(item)
        return result
    if isinstance(value, (list, tuple)):
        return [_without_market_fields(item) for item in value]
    return value


def _stable_material(seed: int, game_id: str, model_version: str, value: str) -> str:
    return hashlib.sha256(
        f"{seed}|{game_id}|{model_version}|{value}".encode("utf-8")
    ).hexdigest()


def _canonical_json(value: Any) -> str:
    try:
        return json.dumps(
            _plain_json_value(value),
            allow_nan=False,
            ensure_ascii=True,
            sort_keys=True,
            separators=(",", ":"),
        )
    except (TypeError, ValueError, OverflowError) as error:
        raise ValueError(f"canonical JSON is invalid: {error}") from error


def _simulation_snapshot(value: Any) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise TypeError("simulation payload must be a mapping")
    frozen = _snapshot_value(value, path="simulation snapshot", depth=0)
    if not isinstance(frozen, Mapping):
        raise ValueError("simulation snapshot must be a mapping")
    return frozen


def _snapshot_value(value: Any, *, path: str, depth: int) -> Any:
    if depth > 64:
        raise ValueError("simulation snapshot nesting exceeds 64")
    if isinstance(value, Mapping):
        if type(value) is not dict and not isinstance(value, MappingProxyType):
            raise ValueError("simulation snapshot requires plain dictionaries")
        result: dict[str, Any] = {}
        try:
            items = tuple(value.items())
        except (RuntimeError, TypeError, ValueError) as error:
            raise ValueError("simulation snapshot mapping is unstable") from error
        for key, item in items:
            if type(key) is not str:
                raise ValueError("simulation snapshot keys must be strings")
            if key in result:
                raise ValueError("simulation snapshot has duplicate keys")
            result[key] = _snapshot_value(
                item,
                path=f"{path}.{key}",
                depth=depth + 1,
            )
        return MappingProxyType(result)
    if type(value) in (list, tuple):
        return tuple(
            _snapshot_value(item, path=f"{path}[{index}]", depth=depth + 1)
            for index, item in enumerate(value)
        )
    if value is None or type(value) in (str, bool, int):
        return value
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError(f"simulation snapshot number is not finite: {path}")
        return value
    raise ValueError(f"simulation snapshot contains unsupported type: {path}")


def _plain_json_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _plain_json_value(item) for key, item in value.items()}
    if type(value) in (list, tuple):
        return [_plain_json_value(item) for item in value]
    if value is None or type(value) in (str, bool, int, float):
        return value
    raise TypeError(f"unsupported canonical JSON type: {type(value).__name__}")


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _number(mapping: Mapping[str, Any], *keys: str, default: float) -> float:
    for key in keys:
        value = mapping.get(key)
        if value is not None:
            try:
                result = float(value)
            except (TypeError, ValueError):
                continue
            if math.isfinite(result):
                return result
    return float(default)


def _text(mapping: Mapping[str, Any], *keys: str, default: str) -> str:
    for key in keys:
        value = mapping.get(key)
        if value is not None and str(value).strip():
            return str(value)
    return default


def _round(value: float) -> float:
    return round(float(value), 6)


__all__ = [
    "MINIMUM_DRAWS",
    "PERCENTILES",
    "SimulationResult",
    "baseball_input_hash",
    "build_compiled_offense_lineage",
    "run_simulation",
    "simulate",
    "simulate_game",
    "stable_seed",
    "validate_compiled_offense_lineage",
]
