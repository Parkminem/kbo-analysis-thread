"""Stable, local-only builders shared by the V2 live pipeline tests."""

from __future__ import annotations

import atexit
from copy import deepcopy
from datetime import datetime
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Any

import yaml

from analysis_tools.model_v2.config import load_config
from analysis_tools.model_v2.fit import FEATURE_ALLOWLISTS, LABEL_ALLOWLISTS
from analysis_tools.model_v2.training_data import _jsonable


ROOT = Path(__file__).resolve().parents[2]
SHA_A = "sha256:" + "a" * 64
SHA_B = "sha256:" + "b" * 64
SHA_C = "sha256:" + "c" * 64
SHA_D = "sha256:" + "d" * 64
_OWNED_TEMPORARY_FIXTURES: set[tempfile.TemporaryDirectory] = set()


def _cleanup_owned_temporary_fixtures():
    owners = tuple(_OWNED_TEMPORARY_FIXTURES)
    _OWNED_TEMPORARY_FIXTURES.clear()
    for owner in owners:
        owner.cleanup()


atexit.register(_cleanup_owned_temporary_fixtures)


class _TemporaryFixture(dict):
    """A dictionary fixture that also owns its temporary directory."""

    def __init__(self, temporary_directory: tempfile.TemporaryDirectory, **values):
        super().__init__(**values)
        self._temporary_directory = temporary_directory
        _OWNED_TEMPORARY_FIXTURES.add(temporary_directory)

    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError as error:
            raise AttributeError(name) from error

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.cleanup()

    def cleanup(self):
        _OWNED_TEMPORARY_FIXTURES.discard(self._temporary_directory)
        self._temporary_directory.cleanup()


def starter_pitcher_ratio_bounds_contract(
    *,
    traffic_lower: float = 0.65,
    traffic_upper: float = 1.35,
    damage_lower: float = 0.65,
    damage_upper: float = 1.35,
) -> dict[str, Any]:
    return {
        "schema_version": "starter-pitcher-ratio-bounds.v1",
        "status": "fitted",
        "method": "median-normalized-linear-quantile-v1",
        "source_family": "starter-appearance",
        "source_features": [
            "prior_appearances",
            "prior_batters_faced",
            "prior_hits",
            "prior_walks_hbp",
            "prior_runs",
        ],
        "minimum_sample_size": 20,
        "eligible_sample_size": 100,
        "lower_quantile": 0.10,
        "upper_quantile": 0.90,
        "safety_domain": {"lower": 0.25, "upper": 4.0},
        "reference_rates": {"traffic": 0.33, "damage": 0.40},
        "traffic": {"lower": traffic_lower, "upper": traffic_upper},
        "damage": {"lower": damage_lower, "upper": damage_upper},
    }


def starter_pitcher_ratio_bounds_contract_v2(
    *,
    traffic_lower: float = 0.65,
    traffic_upper: float = 1.35,
    damage_lower: float = 0.65,
    damage_upper: float = 1.35,
) -> dict[str, Any]:
    return {
        "schema_version": "starter-pitcher-ratio-bounds.v2",
        "status": "fitted",
        "method": "median-normalized-linear-quantile-v1",
        "source_family": "starter-appearance",
        "source_features": [
            "prior_appearances",
            "prior_batters_faced",
            "prior_hits",
            "prior_walks_hbp",
            "prior_runs",
        ],
        "minimum_sample_sizes": {
            "unique_game_team": 20,
            "unique_pitchers": 5,
            "traffic": 20,
            "damage": 20,
        },
        "sample_counts": {
            "unique_game_team": 100,
            "unique_pitchers": 30,
            "traffic": 100,
            "damage": 100,
        },
        "lower_quantile": 0.10,
        "upper_quantile": 0.90,
        "safety_domain": {"lower": 0.25, "upper": 4.0},
        "reference_rates": {"traffic": 0.33, "damage": 0.40},
        "traffic": {"lower": traffic_lower, "upper": traffic_upper},
        "damage": {"lower": damage_lower, "upper": damage_upper},
    }


def fitted_artifact(
    *,
    empirical_bayes_k: float = 40.0,
    starter_outs: float = 15.0,
    include_starter_ratio_bounds: bool = True,
    fit_schema_version: str = "1.0",
) -> dict[str, Any]:
    label_means = {
        "starter-appearance": {
            "outs": starter_outs,
            "batters_faced": 22.0,
            "hits": 5.2,
            "walks": 1.8,
            "hit_by_pitch": 0.3,
            "walks_hbp": 2.1,
            "home_runs": 0.7,
            "strikeouts": 5.4,
            "runs": 2.4,
            "exit_before_4": 0.08,
            "exit_before_5": 0.25,
            "exit_before_6": 0.55,
        },
        "team-game-segment": {
            "traffic": 4.2,
            "hits": 3.1,
            "walks": 1.1,
            "hit_by_pitch": 0.2,
            "extra_base_hits": 0.9,
            "home_runs": 0.35,
            "gdp": 0.3,
            "lob": 2.8,
            "runs": 2.0,
        },
        "reliever-appearance": {
            "entry_inning": 7.0,
            "pitches": 18.0,
            "inherited_runners": 0.4,
            "runs": 0.5,
        },
        "bullpen-segment": {
            "outs": 9.0,
            "innings": 3.0,
            "runs": 1.3,
        },
    }
    parameters = {
        "fit_schema_version": fit_schema_version,
        "feature_schema_version": "2.0",
        "feature_allowlists": {
            family: list(names) for family, names in FEATURE_ALLOWLISTS.items()
        },
        "label_allowlists": {
            family: list(names) for family, names in LABEL_ALLOWLISTS.items()
        },
        "transformations": {
            "scalar_features": "arithmetic_mean_by_row_family",
            "non_scalar_features": "retained_in_schema_but_not_averaged",
        },
        "selected_prior_strengths": {
            "empirical_bayes_k": empirical_bayes_k,
            "ewma_half_life_days": 14.0,
        },
        "estimators": {
            family: {
                "feature_names": list(FEATURE_ALLOWLISTS[family]),
                "label_names": list(LABEL_ALLOWLISTS[family]),
                "feature_means": {},
                "label_means": means,
                "row_count": 1,
            }
            for family, means in label_means.items()
        },
    }
    if include_starter_ratio_bounds:
        parameters["starter_pitcher_ratio_bounds"] = (
            starter_pitcher_ratio_bounds_contract_v2()
            if fit_schema_version == "1.1"
            else starter_pitcher_ratio_bounds_contract()
        )
    return {
        "schema_version": "2.0",
        "model_version": "kbo-v2-fit-v1",
        "generated_at": datetime.fromisoformat("2026-07-20T12:00:00+09:00"),
        "fitted_at": datetime.fromisoformat("2026-07-20T12:00:00+09:00"),
        "training_started_at": datetime.fromisoformat("2025-03-01T18:30:00+09:00"),
        "training_ended_at": datetime.fromisoformat("2025-10-01T18:30:00+09:00"),
        "feature_schema_hash": SHA_A,
        "parameter_hash": _fit_parameter_hash(parameters),
        "training_data_hash": SHA_C,
        "source_hashes": [SHA_D],
        "reference_stats_revision": "sha256:" + "e" * 64,
        "parameters": parameters,
        "metrics": {
            "provenance": {
                "schema_version": "1.0",
                "seed": 20260714,
                "library_versions": {},
                "git_commit": "a" * 40,
                "source_hash_count": 1,
                "source_hash_set_hash": SHA_D,
                "training_date_range": {
                    "start": "2025-03-01",
                    "end": "2025-10-01",
                },
                "row_count": 4,
            },
            "row_counts": {
                family: 1 for family in FEATURE_ALLOWLISTS
            },
        },
    }


def write_artifact(path: str | Path, artifact: dict[str, Any] | None = None) -> Path:
    target = Path(path)
    if target.suffix.lower() != ".json":
        target = target / "fitted.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(_json_bytes(artifact if artifact is not None else fitted_artifact()))
    return target


def _json_bytes(value: Any) -> bytes:
    return (
        json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=True,
            default=_json_default,
        ).encode("utf-8")
        + b"\n"
    )


def _json_default(value: Any) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    raise TypeError(f"unsupported JSON value: {type(value).__name__}")


def _fit_parameter_hash(parameters: dict[str, Any]) -> str:
    canonical = json.dumps(
        _jsonable(parameters),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(canonical).hexdigest()


def repository_config():
    return load_config(ROOT / "config" / "model_v2.yaml")


def final_lineup(team_id: str = "AWAY") -> dict[str, Any]:
    return {
        "status": "final",
        "final_lineup": True,
        "team_id": team_id,
        "players": [
            {
                "slot": slot,
                "player_id": f"{team_id}-H{slot}",
                "name": f"{team_id} Hitter {slot}",
                "team_id": team_id,
            }
            for slot in range(1, 10)
        ],
    }


def hitter_profiles(count: int = 9, team_id: str = "AWAY") -> dict[str, Any]:
    players = []
    for slot in range(1, count + 1):
        players.append(
            {
                "slot": slot,
                "player_id": f"{team_id}-H{slot}",
                "name": f"{team_id} Hitter {slot}",
                "team_id": team_id,
                "expected_pa": max(3.2, 4.9 - slot * 0.17),
                "obp": 0.330 + (slot % 3) * 0.005,
                "bb_rate": 0.085,
                "contact_rate": 0.740,
                "speed": 0.500,
                "slg": 0.410 + (slot % 4) * 0.005,
                "iso": 0.160,
                "xbh_rate": 0.075,
                "hr_rate": 0.030,
                "gdp_rate": 0.045,
                "cs_rate": 0.055,
                "runner_out_rate": 0.020,
                "pitch_responses": [],
                "velocity_responses": [],
            }
        )
    return {"team_id": team_id, "players": players}


def visual_players(
    count: int = 9,
    team_id: str = "AWAY",
    *,
    high_response: bool = False,
) -> dict[str, Any]:
    response_adjustment = 0.15 if high_response else 0.0
    return {
        "team_id": team_id,
        "players": [
            {
                "player_id": f"{team_id}-H{slot}",
                "pitch_responses": [
                    {
                        "label": "fastball",
                        "avg": 0.270 + slot * 0.002 + response_adjustment,
                        "opportunities": 80 + slot,
                    }
                ],
                "velocity_responses": [
                    {
                        "label": "140-149",
                        "avg": 0.265 + slot * 0.002 + response_adjustment,
                        "opportunities": 70 + slot,
                    }
                ],
            }
            for slot in range(1, count + 1)
        ],
    }


def batting_cycle(team_id: str = "AWAY") -> dict[str, Any]:
    return {
        "team_id": team_id,
        "plate_appearances": 60,
        "traffic_rate": 0.335,
        "damage_rate": 0.405,
        "traffic_change": 0.005,
        "damage_change": 0.008,
        "as_of": "2026-07-20T18:00:00+09:00",
    }


def strongly_rising_cycle(team_id: str = "AWAY") -> dict[str, Any]:
    value = batting_cycle(team_id)
    value.update(
        {
            "plate_appearances": 80,
            "traffic_rate": 0.420,
            "damage_rate": 0.520,
            "traffic_change": 0.120,
            "damage_change": 0.160,
        }
    )
    return value


def starter_profile(team_id: str = "HOME") -> dict[str, Any]:
    return {
        "starter_id": f"{team_id}-SP",
        "handedness": "R" if team_id == "HOME" else "L",
        "pitch_mix": [
            {"pitch_type": "fastball", "usage": 0.52},
            {"pitch_type": "slider", "usage": 0.28},
            {"pitch_type": "changeup", "usage": 0.20},
        ],
        "name": f"{team_id} Starter",
        "team_id": team_id,
        "role": "established_starter",
        "appearances": 12,
        "outs": 198,
        "batters_faced": 274,
        "hits": 61,
        "walks_hbp": 21,
        "home_runs": 7,
        "strikeouts": 72,
        "runs": 25,
        "pitch_mix_opportunities": 960,
    }


def starter_prior_means() -> dict[str, float]:
    return deepcopy(
        fitted_artifact()["parameters"]["estimators"]["starter-appearance"][
            "label_means"
        ]
    )


def starter(team_id: str = "HOME") -> dict[str, Any]:
    return {
        "identity": {
            "player_id": f"{team_id}-SP",
            "name": f"{team_id} Starter",
            "team_id": team_id,
        },
        "profile": starter_profile(team_id),
        "prior_means": starter_prior_means(),
    }


def priors() -> dict[str, Any]:
    return {
        family: deepcopy(estimator["label_means"])
        for family, estimator in fitted_artifact()["parameters"][
            "estimators"
        ].items()
    }


def fitted_priors():
    from analysis_tools.model_v2.live_priors import FittedLivePriors

    artifact = fitted_artifact()
    return FittedLivePriors(
        model_version=artifact["model_version"],
        feature_schema_hash=artifact["feature_schema_hash"],
        parameter_hash=artifact["parameter_hash"],
        fitted_artifact_hash=SHA_C,
        response_prior_strength=40.0,
        label_means=priors(),
        pitcher_only_ratio_bounds={
            "traffic": {"lower": 0.65, "upper": 1.35},
            "damage": {"lower": 0.65, "upper": 1.35},
        },
        pitcher_only_ratio_bounds_status="fitted",
        pitcher_only_ratio_bounds_sample_size=100,
    )


def live_config() -> dict[str, Any]:
    return {
        "minimum_hitter_profiles": 7,
        "cycle_minimum_plate_appearances": 20,
        "cycle_prior_plate_appearances": 120.0,
        "cycle_max_traffic_adjustment": 0.035,
        "cycle_max_damage_adjustment": 0.055,
        "bullpen_bridge_innings": 1.0,
        "bullpen_late_innings": 1.8,
        "bullpen_quality_run_weight": 0.35,
        "context_base_confidence": 0.92,
    }


def bullpen_profile(
    team_id: str = "HOME",
    *,
    core_consecutive: bool = False,
    noncore_consecutive: bool = False,
    core_last_game_runs: int = 0,
) -> dict[str, Any]:
    result = {
        "team_id": team_id,
        "as_of": "2026-07-20T23:00:00+09:00",
        "relievers": [
            {
                "player_id": f"{team_id}-RP{index}",
                "name": f"{team_id} Reliever {index}",
                "role_tier": tier,
                "availability": availability,
                "prior_outs": 60 - index * 3,
                "prior_runs": 7 + index,
                "recent_pitches": [0, index * 3, index * 2],
                "recent_runs": [0, 0, 0],
            }
            for index, (tier, availability) in enumerate(
                (("core", 0.95), ("bridge", 0.88), ("middle", 0.82), ("low", 0.75)),
                1,
            )
        ],
    }
    if core_consecutive:
        result["relievers"][0]["recent_pitches"] = [24, 22, 0]
    if noncore_consecutive:
        result["relievers"][-1]["recent_pitches"] = [20, 18, 0]
    result["relievers"][0]["recent_runs"][0] = core_last_game_runs
    return result


def game(
    *,
    duplicate_home_slot: bool = False,
    unknown_hitter: bool = False,
    source_captured_at: str = "2026-07-21T17:30:00+09:00",
    total: float = 8.5,
    odds: dict[str, float] | None = None,
) -> dict[str, Any]:
    home_lineup = final_lineup("HOME")
    if duplicate_home_slot:
        home_lineup["players"][1]["slot"] = home_lineup["players"][0]["slot"]
    if unknown_hitter:
        home_lineup["players"][-1]["player_id"] = "UNKNOWN-HITTER"
        home_lineup["players"][-1]["name"] = "Unknown Hitter"
    return {
        "game_id": "20260721-AWAY-HOME-01",
        "game_date": "2026-07-21",
        "scheduled_first_pitch": "2026-07-21T18:30:00+09:00",
        "away_team_id": "AWAY",
        "home_team_id": "HOME",
        "venue_id": "SEOUL-01",
        "status": "scheduled",
        "source_captured_at": source_captured_at,
        "away_lineup": final_lineup("AWAY"),
        "home_lineup": home_lineup,
        "away_hitter_profiles": hitter_profiles(team_id="AWAY"),
        "home_hitter_profiles": hitter_profiles(team_id="HOME"),
        "market": {
            "total": total,
            "odds": deepcopy(odds or {"away": 1.95, "home": 1.85}),
        },
    }


def bundle() -> dict[str, Any]:
    return {
        "game": game(),
        "away": {
            "lineup": final_lineup("AWAY"),
            "hitters": hitter_profiles(team_id="AWAY"),
            "visual": visual_players(team_id="AWAY"),
            "batting_cycle": batting_cycle("AWAY"),
            "starter": starter("AWAY"),
            "bullpen": bullpen_profile("AWAY"),
        },
        "home": {
            "lineup": final_lineup("HOME"),
            "hitters": hitter_profiles(team_id="HOME"),
            "visual": visual_players(team_id="HOME"),
            "batting_cycle": batting_cycle("HOME"),
            "starter": starter("HOME"),
            "bullpen": bullpen_profile("HOME"),
        },
    }


def config() -> dict[str, Any]:
    return deepcopy(
        yaml.safe_load((ROOT / "config" / "model_v2.yaml").read_text(encoding="utf-8"))
    )


def v1_pick(side: str = "HOME") -> dict[str, Any]:
    return {
        "game_id": game()["game_id"],
        "model_version": "legacy-v1",
        "side": side,
        "total": "OVER",
        "handicap_side": side,
        "handicap": -1.5 if side == "HOME" else 1.5,
    }


def v2_projection(
    *, home: float = 0.61, away: float = 0.39, tie: float = 0.0
) -> dict[str, Any]:
    return {
        "game_id": game()["game_id"],
        "model_version": "kbo-v2.0.0",
        "status": "final",
        "final_lineup": True,
        "away_expected_runs": 3.8,
        "home_expected_runs": 4.6,
        "away_win_probability": away,
        "home_win_probability": home,
        "tie_probability": tie,
        "expected_total_runs": 8.4,
        "expected_run_margin": 0.8,
        "feature_schema_hash": SHA_A,
        "parameter_hash": SHA_B,
        "fitted_artifact_hash": SHA_C,
        "input_hash": SHA_D,
    }


def full_product_projection() -> dict[str, Any]:
    value = v2_projection()
    value["products"] = {
        "side": {"selection": "HOME", "probability": 0.61},
        "total": {"selection": "OVER", "line": 8.0, "probability": 0.57},
        "handicap": {"selection": "HOME", "line": -1.5, "probability": 0.54},
    }
    return value


def opposite_side_and_handicap_projection() -> dict[str, Any]:
    value = full_product_projection()
    value["products"]["handicap"]["selection"] = "AWAY"
    value["products"]["handicap"]["line"] = 1.5
    return value


def temporary_manifest(source_path: str | Path | None = None) -> dict[str, Any]:
    temporary_directory = tempfile.TemporaryDirectory()
    root = Path(temporary_directory.name) / "repository"
    root.mkdir()
    artifact = fitted_artifact()
    try:
        manifest_path, resolved_source = _write_live_manifest(
            root,
            source_path=source_path,
            source_payload={
                "schema_version": "kbo-pregame-snapshot.v1",
                "games": [game()],
            },
            artifact=artifact,
        )
    except Exception:
        temporary_directory.cleanup()
        raise
    return _TemporaryFixture(
        temporary_directory,
        root=root.resolve(),
        manifest=manifest_path.resolve(),
        source=resolved_source.resolve(),
    )


def _write_live_manifest(
    root: Path,
    *,
    source_path: str | Path | None,
    source_payload: dict[str, Any],
    artifact: dict[str, Any],
    fitted_contract_parameter_hash: str | None = None,
) -> tuple[Path, Path]:
    source_reference = Path(source_path or "sources/live-source.json")
    fixture_base = root.parent.resolve()
    if source_reference.is_absolute():
        raise ValueError("fixture source path must be relative")
    resolved_source = (root / source_reference).resolve()
    if not resolved_source.is_relative_to(fixture_base):
        raise ValueError("fixture source path escapes the temporary base")
    resolved_source.parent.mkdir(parents=True, exist_ok=True)
    source_bytes = _json_bytes(source_payload)
    resolved_source.write_bytes(source_bytes)
    artifact_bytes = _json_bytes(artifact)
    source_id = "final"
    first_game = source_payload["games"][0]
    manifest = {
        "schema_version": "live-source-manifest.v1",
        "game_date": first_game["game_date"],
        "generated_at": first_game["source_captured_at"],
        "phase": "FINAL",
        "final_snapshot_source_id": source_id,
        "fitted_contract": {
            "feature_schema_hash": artifact["feature_schema_hash"],
            "parameter_hash": (
                artifact["parameter_hash"]
                if fitted_contract_parameter_hash is None
                else fitted_contract_parameter_hash
            ),
            "fitted_artifact_hash": _sha256_bytes(artifact_bytes),
        },
        "sources": [
            {
                "source_id": source_id,
                "kind": "final_snapshot",
                "path": source_reference.as_posix(),
                "sha256": _sha256_bytes(source_bytes),
                "captured_at": first_game["source_captured_at"],
                "game_id": first_game["game_id"],
            }
        ],
    }
    manifest_path = root / "live-source-manifest.json"
    manifest_path.write_bytes(_json_bytes(manifest))
    return manifest_path, resolved_source


def _sha256_bytes(value: bytes) -> str:
    return "sha256:" + hashlib.sha256(value).hexdigest()


def slate_args(
    *,
    one_invalid_game: bool = False,
    output_suffix: str = "",
    fitted_parameter_hash: str | None = None,
    total: float = 8.5,
    odds: dict[str, float] | None = None,
    mode: str = "prospective",
    with_shadow_start: bool = False,
    with_thresholds: bool = True,
) -> dict[str, Any]:
    temporary_directory = tempfile.TemporaryDirectory()
    repository_root = Path(temporary_directory.name) / "repository"
    repository_root.mkdir()

    artifact = fitted_artifact()
    fitted_path = write_artifact(repository_root / "fitted.json", artifact)
    source_payload: dict[str, Any] = {
        "schema_version": "kbo-pregame-snapshot.v1",
        "games": [game(total=total, odds=odds)],
    }
    if one_invalid_game:
        invalid_game = game(unknown_hitter=True, total=total, odds=odds)
        invalid_game["game_id"] = "20260721-AWAY-HOME-02"
        invalid_game["invalid"] = True
        source_payload["games"].append(invalid_game)
    if with_thresholds:
        source_payload["thresholds"] = {
            "total": total,
            "home": 0.55,
            "away": 0.45,
        }
    manifest_path, _source = _write_live_manifest(
        repository_root,
        source_path=None,
        source_payload=source_payload,
        artifact=artifact,
        fitted_contract_parameter_hash=fitted_parameter_hash,
    )

    config_path = repository_root / "model_v2.yaml"
    config_path.write_bytes((ROOT / "config" / "model_v2.yaml").read_bytes())
    suffix = f"-{output_suffix}" if output_suffix else ""
    output_root = repository_root / f"outputs{suffix}"
    report_root = repository_root / f"reports{suffix}"
    output_root.mkdir()
    report_root.mkdir()
    values: dict[str, Any] = {
        "manifest_path": manifest_path.resolve(),
        "fitted_path": fitted_path.resolve(),
        "config_path": config_path.resolve(),
        "repository_root": repository_root.resolve(),
        "mode": mode,
        "output_root": output_root.resolve(),
        "report_root": report_root.resolve(),
    }
    if with_shadow_start:
        v1_root = repository_root / "v1"
        v1_root.mkdir()
        shadow_start_path = repository_root / "shadow-start.json"
        shadow_start_path.write_bytes(
            _json_bytes(
                {
                    "schema_version": "shadow-start.v1",
                    "shadow_start": "2026-07-21T00:00:00+09:00",
                    "created_at": "2026-07-20T23:59:00+09:00",
                    "implementation_commit": "a" * 40,
                    "config_hash": SHA_A,
                    "feature_schema_hash": artifact["feature_schema_hash"],
                    "fitted_artifact_revision": _sha256_bytes(
                        fitted_path.read_bytes()
                    ),
                    "parameter_hash": artifact["parameter_hash"],
                    "v1_freeze_hash": SHA_C,
                    "artifact_store_revision": SHA_D,
                }
            )
        )
        values["v1_root"] = v1_root.resolve()
        values["shadow_start_path"] = shadow_start_path.resolve()
    return _TemporaryFixture(temporary_directory, **values)


def game_hashes(result: dict[str, Any] | None = None) -> dict[str, str]:
    defaults = {
        "feature_schema_hash": SHA_A,
        "parameter_hash": SHA_B,
        "fitted_artifact_hash": SHA_C,
        "input_hash": SHA_D,
    }
    if result is None:
        return defaults
    source = result.get("provenance", result)
    return {name: str(source.get(name, value)) for name, value in defaults.items()}


def baseball_projection(result: dict[str, Any]) -> dict[str, Any]:
    return deepcopy(result["baseball"])


def market_evaluation(result: dict[str, Any]) -> dict[str, Any]:
    return deepcopy(result["market"])


def run_cli(*arguments: str) -> tuple[int, dict[str, Any]]:
    completed = subprocess.run(
        [sys.executable, "-m", "analysis_tools.model_v2.cli", *arguments],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    summary: dict[str, Any] = {}
    for line in reversed(completed.stdout.splitlines()):
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            summary = parsed
            break
    return completed.returncode, summary


def run_replay_fixture() -> tuple[int, dict[str, Any]]:
    values = slate_args(mode="replay", with_shadow_start=True)
    try:
        arguments = [
            "project-slate",
            "--manifest",
            str(values["manifest_path"]),
            "--fitted",
            str(values["fitted_path"]),
            "--config",
            str(values["config_path"]),
            "--repository-root",
            str(values["repository_root"]),
            "--mode",
            values["mode"],
            "--output-root",
            str(values["output_root"]),
            "--report-root",
            str(values["report_root"]),
            "--v1-root",
            str(values["v1_root"]),
            "--shadow-start",
            str(values["shadow_start_path"]),
        ]
        return run_cli(*arguments)
    finally:
        values.cleanup()


__all__ = [
    "fitted_artifact",
    "write_artifact",
    "repository_config",
    "final_lineup",
    "hitter_profiles",
    "visual_players",
    "batting_cycle",
    "strongly_rising_cycle",
    "starter_profile",
    "starter_prior_means",
    "starter",
    "priors",
    "fitted_priors",
    "live_config",
    "bullpen_profile",
    "game",
    "bundle",
    "config",
    "v1_pick",
    "v2_projection",
    "full_product_projection",
    "opposite_side_and_handicap_projection",
    "temporary_manifest",
    "slate_args",
    "game_hashes",
    "baseball_projection",
    "market_evaluation",
    "run_cli",
    "run_replay_fixture",
]
