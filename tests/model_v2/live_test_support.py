"""Stable, local-only builders shared by the V2 live pipeline tests."""

from __future__ import annotations

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Any

import yaml

from analysis_tools.model_v2.config import load_config


ROOT = Path(__file__).resolve().parents[2]
SHA_A = "sha256:" + "a" * 64
SHA_B = "sha256:" + "b" * 64
SHA_C = "sha256:" + "c" * 64
SHA_D = "sha256:" + "d" * 64


class _TemporaryFixture(dict):
    """A dictionary fixture that also owns its temporary directory."""

    def __init__(self, temporary_directory: tempfile.TemporaryDirectory, **values):
        super().__init__(temporary_directory=temporary_directory, **values)
        self._temporary_directory = temporary_directory

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self._temporary_directory.cleanup()


def fitted_artifact(
    *, empirical_bayes_k: float = 40.0, starter_outs: float = 15.0
) -> dict[str, Any]:
    return {
        "schema_version": "2.0",
        "model_version": "kbo-v2-fit-v1",
        "feature_schema_hash": SHA_A,
        "parameter_hash": SHA_B,
        "parameters": {
            "selected_prior_strengths": {
                "empirical_bayes_k": empirical_bayes_k,
                "ewma_half_life_days": 14.0,
            },
            "estimators": {
                "starter-appearance": {
                    "label_means": {
                        "outs": starter_outs,
                        "batters_faced": 22.0,
                        "hits": 5.2,
                        "walks_hbp": 2.1,
                        "home_runs": 0.7,
                        "strikeouts": 5.4,
                        "runs": 2.4,
                        "exit_before_4": 0.08,
                        "exit_before_5": 0.25,
                        "exit_before_6": 0.55,
                    }
                },
                "team-game-segment": {
                    "label_means": {
                        "traffic": 4.2,
                        "hits": 3.1,
                        "walks": 1.1,
                        "extra_base_hits": 0.9,
                        "home_runs": 0.35,
                        "gdp": 0.3,
                        "lob": 2.8,
                        "runs": 2.0,
                    }
                },
                "reliever-appearance": {
                    "label_means": {
                        "entry_inning": 7.0,
                        "pitches": 18.0,
                        "inherited_runners": 0.4,
                        "runs": 0.5,
                    }
                },
                "bullpen-segment": {
                    "label_means": {
                        "outs": 9.0,
                        "innings": 3.0,
                        "runs": 1.3,
                    }
                },
            },
        },
    }


def write_artifact(path: str | Path, artifact: dict[str, Any] | None = None) -> Path:
    target = Path(path)
    if target.suffix.lower() != ".json":
        target = target / "fitted.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(
        json.dumps(
            artifact if artifact is not None else fitted_artifact(),
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=True,
        ).encode("utf-8")
        + b"\n"
    )
    return target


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


def visual_players(count: int = 9, team_id: str = "AWAY") -> dict[str, Any]:
    return {
        "team_id": team_id,
        "players": [
            {
                "player_id": f"{team_id}-H{slot}",
                "pitch_responses": [
                    {
                        "label": "fastball",
                        "avg": 0.270 + slot * 0.002,
                        "opportunities": 80 + slot,
                    }
                ],
                "velocity_responses": [
                    {
                        "label": "140-149",
                        "avg": 0.265 + slot * 0.002,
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


def bullpen_profile(team_id: str = "HOME") -> dict[str, Any]:
    return {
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
            }
            for index, (tier, availability) in enumerate(
                (("core", 0.95), ("bridge", 0.88), ("middle", 0.82), ("low", 0.75)),
                1,
            )
        ],
    }


def game() -> dict[str, Any]:
    return {
        "game_id": "20260721-AWAY-HOME-01",
        "game_date": "2026-07-21",
        "scheduled_first_pitch": "2026-07-21T18:30:00+09:00",
        "away_team_id": "AWAY",
        "home_team_id": "HOME",
        "venue_id": "SEOUL-01",
        "status": "scheduled",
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


def v1_pick() -> dict[str, Any]:
    return {
        "game_id": game()["game_id"],
        "model_version": "legacy-v1",
        "side": "HOME",
        "total": "OVER",
        "handicap_side": "HOME",
        "handicap": -1.5,
    }


def v2_projection() -> dict[str, Any]:
    return {
        "game_id": game()["game_id"],
        "model_version": "kbo-v2.0.0",
        "status": "final",
        "final_lineup": True,
        "away_expected_runs": 3.8,
        "home_expected_runs": 4.6,
        "away_win_probability": 0.39,
        "home_win_probability": 0.61,
        "tie_probability": 0.0,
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


def temporary_manifest() -> dict[str, Any]:
    temporary_directory = tempfile.TemporaryDirectory()
    root = Path(temporary_directory.name)
    source_path = root / "source.json"
    manifest_path = root / "manifest.json"
    output_path = root / "output.json"
    source_bytes = json.dumps(
        bundle(), sort_keys=True, separators=(",", ":")
    ).encode("utf-8") + b"\n"
    source_path.write_bytes(source_bytes)
    source_hash = "sha256:" + hashlib.sha256(source_bytes).hexdigest()
    manifest = {
        "schema_version": "2.0",
        "game_id": game()["game_id"],
        "sources": [
            {
                "kind": "live_bundle",
                "path": str(source_path.resolve()),
                "sha256": source_hash,
            }
        ],
    }
    manifest_path.write_text(
        json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )
    return _TemporaryFixture(
        temporary_directory,
        root=root.resolve(),
        manifest=manifest,
        manifest_path=manifest_path.resolve(),
        source_path=source_path.resolve(),
        source_bytes=source_bytes,
        source_hash=source_hash,
        output_path=output_path.resolve(),
    )


def slate_args() -> dict[str, Any]:
    fixture = temporary_manifest()
    fixture["args"] = [
        "project-live",
        "--manifest",
        str(fixture["manifest_path"]),
        "--output",
        str(fixture["output_path"]),
    ]
    return fixture


def game_hashes() -> dict[str, str]:
    return {
        "feature_schema_hash": SHA_A,
        "parameter_hash": SHA_B,
        "fitted_artifact_hash": SHA_C,
        "input_hash": SHA_D,
    }


def baseball_projection() -> dict[str, Any]:
    value = v2_projection()
    value["projection_kind"] = "baseball"
    value["team_runs"] = {"away": 3.8, "home": 4.6}
    return value


def market_evaluation() -> dict[str, Any]:
    return {
        "game_id": game()["game_id"],
        "projection_kind": "market",
        "baseball_projection_hash": SHA_D,
        "status": "available",
        "products": deepcopy(full_product_projection()["products"]),
    }


def run_cli(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "analysis_tools.model_v2.cli", *arguments],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )


def run_replay_fixture(*arguments: str) -> dict[str, Any]:
    fixture = slate_args()
    result = run_cli(*(arguments or tuple(fixture["args"])))
    fixture["result"] = result
    return fixture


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
