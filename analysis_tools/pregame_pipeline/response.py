from dataclasses import asdict, dataclass
from datetime import date
import hashlib
import json
import math
from pathlib import Path
import re
from typing import Any

from .prepared_cache import atomic_replace, canonical_json_bytes, read_strict_json


@dataclass(frozen=True)
class PlayerResponse:
    player_id: str
    pitch_avg: float
    velocity_avg: float
    pitch_opportunities: int
    velocity_opportunities: int
    pitch_types: tuple[str, ...]
    velocity_bands: tuple[str, ...]


@dataclass(frozen=True)
class ResponseWorkPlan:
    compute_player_ids: tuple[str, ...]
    aggregate_team: bool


def velocity_band(speed: float) -> str:
    if speed < 120:
        return "~120"
    if speed < 135:
        return "120~135"
    if speed < 150:
        return "135~150"
    return "150+"


def starter_fingerprint(starter_profile: dict[str, Any]) -> str:
    pitch_mix, velocity_mix = _response_mixes(starter_profile)
    payload = {
        "player_id": starter_profile["player_id"],
        "full_pitch_mix": sorted(
            pitch_mix,
            key=lambda row: json.dumps(
                row,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ),
        ),
        "top_three_velocity_mix": sorted(
            velocity_mix,
            key=lambda row: json.dumps(
                row,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ),
        ),
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def response_key(*, batter_id, starter_fingerprint, visual_source_hash):
    raw = f"{batter_id}\0{starter_fingerprint}\0{visual_source_hash}".encode()
    return hashlib.sha256(raw).hexdigest()


def plan_response_work(
    *, final_player_ids, added_player_ids, starter_changed, cached_player_ids
):
    cached = set(cached_player_ids)
    requested = (
        tuple(final_player_ids)
        if starter_changed
        else tuple(
            player_id
            for player_id in final_player_ids
            if player_id in set(added_player_ids) or player_id not in cached
        )
    )
    return ResponseWorkPlan(requested, True)


def _response_mixes(starter):
    explicit_pitch = starter.get("full_pitch_mix")
    explicit_velocity = starter.get("top3_velocity_mix")
    if explicit_velocity is None:
        explicit_velocity = starter.get("top_three_velocity_mix")
    if explicit_pitch is None and explicit_velocity is None:
        legacy = starter.get("pitch_mix")
        if not isinstance(legacy, list) or not legacy:
            raise ValueError("starter response pitch mix is unavailable")
        if len(legacy) > 3:
            raise ValueError("legacy starter pitch mix is ambiguous")
        return legacy, legacy
    if (
        not isinstance(explicit_pitch, list)
        or not explicit_pitch
        or not isinstance(explicit_velocity, list)
        or not explicit_velocity
    ):
        raise ValueError(
            "starter full pitch mix and top-three velocity mix are required"
        )
    if len(explicit_velocity) > 3:
        raise ValueError("top-three velocity mix must contain at most three rows")
    return explicit_pitch, explicit_velocity


def _validated_usage(pitch):
    usage = float(pitch["usage"])
    if not math.isfinite(usage) or usage < 0:
        raise ValueError("starter pitch usage must be finite and nonnegative")
    return usage


def compute_player_response(batter, starter):
    stuff = {
        str(row["stuff"]): (
            float(row["avg"]),
            int(row["total"]) if row.get("total") is not None else None,
        )
        for row in batter.get("stuffStats", ())
    }
    velocity = {
        str(row["label"]): (
            float(row["avg"]),
            int(row["abs"]) if row.get("abs") is not None else None,
        )
        for row in batter.get("velocityAvg", ())
    }
    pitch_mix, velocity_mix = _response_mixes(starter)
    pitch_sum = pitch_weight = velocity_sum = velocity_weight = 0.0
    used_pitch = set()
    opportunity_pitch = set()
    used_velocity = set()
    for pitch in pitch_mix:
        usage = _validated_usage(pitch)
        pitch_type = str(pitch["pitch_type"])
        if pitch_type in stuff:
            pitch_sum += usage * stuff[pitch_type][0]
            pitch_weight += usage
            used_pitch.add(pitch_type)
    for pitch in velocity_mix:
        usage = _validated_usage(pitch)
        pitch_type = str(pitch["pitch_type"])
        band = velocity_band(float(pitch["velocity_kph"]))
        if pitch_type in stuff:
            opportunity_pitch.add(pitch_type)
        if band in velocity:
            velocity_sum += usage * velocity[band][0]
            velocity_weight += usage
            used_velocity.add(band)
    if pitch_weight <= 0 or velocity_weight <= 0:
        raise ValueError("response coverage is empty")
    metadata = batter.get("opportunity_metadata", {})
    if not isinstance(metadata, dict):
        raise ValueError("response opportunity metadata must be an object")
    if opportunity_pitch and all(
        stuff[label][1] is not None for label in opportunity_pitch
    ):
        pitch_opportunities = sum(
            stuff[label][1] for label in opportunity_pitch
        )
    else:
        pitch_opportunities = int(metadata["pitch_opportunities"])
    if used_velocity and all(
        velocity[label][1] is not None for label in used_velocity
    ):
        velocity_opportunities = sum(
            velocity[label][1] for label in used_velocity
        )
    else:
        velocity_opportunities = int(metadata["velocity_opportunities"])
    if pitch_opportunities <= 0:
        raise ValueError("pitch response samples must be positive")
    if velocity_opportunities <= 0:
        raise ValueError("velocity response samples must be positive")
    return PlayerResponse(
        player_id=str(batter["player_id"]),
        pitch_avg=round(pitch_sum / pitch_weight, 3),
        velocity_avg=round(velocity_sum / velocity_weight, 3),
        pitch_opportunities=pitch_opportunities,
        velocity_opportunities=velocity_opportunities,
        pitch_types=tuple(sorted(used_pitch)),
        velocity_bands=tuple(sorted(used_velocity)),
    )


def aggregate_team_response(players, slots):
    ordered = [players[player_id] for _, player_id in sorted(slots.items())]
    top_six = ordered[:6]
    return {
        "all": {
            "pitch_avg": sum(row.pitch_avg for row in ordered) / len(ordered),
            "velocity_avg": sum(row.velocity_avg for row in ordered) / len(ordered),
        },
        "top_six": {
            "pitch_avg": sum(row.pitch_avg for row in top_six) / len(top_six),
            "velocity_avg": sum(row.velocity_avg for row in top_six) / len(top_six),
        },
    }


class ResponseCache:
    def __init__(self, root: Path):
        self.root = root

    def path_for(self, game_date: date, key: str) -> Path:
        if not re.fullmatch(r"[0-9a-f]{64}", key):
            raise ValueError("invalid response cache key")
        return (
            self.root / game_date.isoformat() / "prepared"
            / "responses" / f"{key}.json"
        )

    def write(self, game_date, key, response, *, source_hashes):
        payload = {
            "schema_version": "player-response.v1",
            "cache_key": key,
            "source_hashes": sorted(source_hashes),
            "response": asdict(response),
        }
        atomic_replace(self.path_for(game_date, key), canonical_json_bytes(payload))
        return self.path_for(game_date, key)

    def read(self, game_date, key):
        payload = read_strict_json(self.path_for(game_date, key))
        if payload.get("schema_version") != "player-response.v1":
            raise ValueError("response cache schema mismatch")
        if payload.get("cache_key") != key:
            raise ValueError("response cache key mismatch")
        row = payload["response"]
        return PlayerResponse(
            player_id=row["player_id"],
            pitch_avg=float(row["pitch_avg"]),
            velocity_avg=float(row["velocity_avg"]),
            pitch_opportunities=int(row["pitch_opportunities"]),
            velocity_opportunities=int(row["velocity_opportunities"]),
            pitch_types=tuple(row["pitch_types"]),
            velocity_bands=tuple(row["velocity_bands"]),
        )
