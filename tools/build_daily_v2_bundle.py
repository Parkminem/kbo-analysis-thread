#!/usr/bin/env python3
"""Build a strict V2 replay bundle from a frozen daily review snapshot."""

from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import math
from pathlib import Path
from typing import Any

from analysis_tools.pregame_pipeline.bullpen import (
    build_bullpen_ledger,
    build_team_bullpen_profile,
    merge_role_evidence,
)


KST = timezone(timedelta(hours=9))
TEAM_IDS = {
    "한화": "HH",
    "KIA": "KIA",
    "NC": "NC",
    "LG": "LG",
    "SSG": "SSG",
    "롯데": "LT",
    "삼성": "SS",
    "키움": "WO",
}
PARKS = {
    "광주 KIA 챔피언스필드": {"venue_id": "GWANGJU", "roof_state": "open"},
    "서울 잠실야구장": {"venue_id": "JAMSIL", "roof_state": "open"},
    "부산 사직야구장": {"venue_id": "SAJIK", "roof_state": "open"},
    "서울 고척스카이돔": {"venue_id": "GOCHEOK", "roof_state": "closed"},
}
POSITION_IDS = {
    "지명타자": "DH",
    "포수": "C",
    "1루수": "1B",
    "2루수": "2B",
    "3루수": "3B",
    "유격수": "SS",
    "좌익수": "LF",
    "중견수": "CF",
    "우익수": "RF",
}
PITCH_TYPES = {
    "FAST": "포심",
    "TWOS": "투심",
    "SINK": "싱커",
    "SLID": "슬라이더",
    "SWEE": "스위퍼",
    "CUTT": "커터",
    "CHUP": "체인지업",
    "FORK": "포크",
    "CURV": "커브",
}
PITCH_NAMES = {
    "포심": "fastball",
    "투심": "two_seam",
    "싱커": "sinker",
    "슬라이더": "slider",
    "스위퍼": "sweeper",
    "커터": "cutter",
    "체인지업": "changeup",
    "포크": "forkball",
    "커브": "curveball",
}
EXPECTED_PA = (4.73, 4.56, 4.39, 4.22, 4.05, 3.88, 3.71, 3.54, 3.37)
LEAGUE = {
    "obp": 0.330,
    "bb_rate": 0.085,
    "contact_rate": 0.740,
    "slg": 0.410,
    "iso": 0.160,
    "xbh_rate": 0.075,
    "hr_rate": 0.030,
    "speed": 0.500,
    "gdp_rate": 0.045,
    "cs_rate": 0.055,
    "runner_out_rate": 0.020,
}


def innings_to_outs(value: str | float | int) -> int:
    text = str(value)
    whole, dot, fraction = text.partition(".")
    partial = int(fraction or "0") if dot else 0
    if partial not in (0, 1, 2):
        raise ValueError(f"invalid baseball innings: {value}")
    return int(whole) * 3 + partial


def stabilize_rate(observed: float, opportunities: int, prior: float, strength: int = 40) -> float:
    if opportunities < 0 or strength <= 0:
        raise ValueError("opportunities and strength are invalid")
    value = (float(observed) * opportunities + prior * strength) / (opportunities + strength)
    return max(0.0, min(1.0, value))


def choose_statiz_row(rows: list[dict[str, Any]], name: str, team_id: str, position: str) -> dict[str, Any]:
    matches = [row for row in rows if row.get("name") == name]
    if not matches:
        raise KeyError(f"Statiz row unavailable: {team_id} {name}")
    if len(matches) == 1:
        return matches[0]
    if name == "박건우" and team_id == "NC":
        return next(row for row in matches if row.get("position") != "C")
    if name == "박건우" and team_id == "LT":
        return next(row for row in matches if row.get("position") == "C")
    exact = [row for row in matches if row.get("position") == position]
    if len(exact) == 1:
        return exact[0]
    return max(matches, key=lambda row: int(row.get("PA", 0)))


def _load(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _dump(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")


def _sha256(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def _team_id(name: str) -> str:
    try:
        return TEAM_IDS[name]
    except KeyError as error:
        raise ValueError(f"unknown KBO team: {name}") from error


def _handedness(raw: str) -> str:
    return "L" if str(raw).startswith("좌") else "R"


def _preview(date_root: Path, game_id: str) -> dict[str, Any]:
    path = date_root / "sources" / "naver-public-1741" / game_id / "preview.json"
    return _load(path)["payload"]["result"]["previewData"]


def _lineup(raw: dict[str, Any], team_id: str) -> dict[str, Any]:
    players = []
    for row in raw["fullLineUp"]:
        if "batorder" not in row:
            continue
        players.append(
            {
                "slot": int(row["batorder"]),
                "player_id": str(row["playerCode"]),
                "name": row["playerName"],
                "position": POSITION_IDS.get(row.get("positionName"), row.get("positionName", "UNK")),
                "team_id": team_id,
            }
        )
    players.sort(key=lambda row: row["slot"])
    if [row["slot"] for row in players] != list(range(1, 10)):
        raise ValueError(f"incomplete final lineup: {team_id}")
    return {"team_id": team_id, "status": "final", "final_lineup": True, "players": players}


def _starter_identity(raw: dict[str, Any], team_id: str) -> dict[str, Any]:
    info = raw["playerInfo"]
    return {
        "team_id": team_id,
        "player_id": str(info["pCode"]),
        "name": info["name"],
        "handedness": _handedness(info.get("hitType", "")),
    }


def _strict_snapshot(legacy: dict[str, Any], date_root: Path, generated_at: str) -> dict[str, Any]:
    games = []
    for game in legacy["games"]:
        preview = _preview(date_root, game["game_id"])
        away_id = _team_id(game["away"])
        home_id = _team_id(game["home"])
        game_time = preview["gameInfo"].get("gtime", "18:30")
        games.append(
            {
                "game_id": game["game_id"],
                "game_date": legacy["game_date"],
                "scheduled_first_pitch": f"{legacy['game_date']}T{game_time}:00+09:00",
                "source_captured_at": legacy["generated_at"],
                "away_team_id": away_id,
                "home_team_id": home_id,
                "away_starter": _starter_identity(preview["awayStarter"], away_id),
                "home_starter": _starter_identity(preview["homeStarter"], home_id),
                "away_lineup": _lineup(preview["awayTeamLineUp"], away_id),
                "home_lineup": _lineup(preview["homeTeamLineUp"], home_id),
                "referenced_source_ids": [
                    "baseball-evidence",
                    "visual-response",
                    "game-context",
                    "market-thresholds",
                ],
            }
        )
    return {
        "schema_version": "kbo-pregame-snapshot.v1",
        "game_date": legacy["game_date"],
        "phase": "FINAL",
        "generated_at": generated_at,
        "adapted_from_snapshot_id": legacy["snapshot_id"],
        "games": games,
    }


def _raw_rate(numerator: float, denominator: float, default: float) -> float:
    return default if denominator <= 0 else max(0.0, min(1.0, numerator / denominator))


def _hitter_profile(row: dict[str, Any], lineup_row: dict[str, Any]) -> dict[str, Any]:
    pa = int(row["PA"])
    attempts = int(row["SB"]) + int(row["CS"])
    observed = {
        "obp": float(row["OBP"]),
        "bb_rate": _raw_rate(row["BB"], pa, LEAGUE["bb_rate"]),
        "contact_rate": 1.0 - _raw_rate(row["SO"], pa, 1.0 - LEAGUE["contact_rate"]),
        "slg": float(row["SLG"]),
        "iso": max(0.0, float(row["SLG"]) - float(row["AVG"])),
        "xbh_rate": _raw_rate(row["2B"] + row["3B"] + row["HR"], pa, LEAGUE["xbh_rate"]),
        "hr_rate": _raw_rate(row["HR"], pa, LEAGUE["hr_rate"]),
        "speed": max(0.0, min(1.0, 0.5 + 4.0 * (row["SB"] - row["CS"]) / max(1, pa))),
        "gdp_rate": _raw_rate(row["GDP"], pa, LEAGUE["gdp_rate"]),
        "cs_rate": _raw_rate(row["CS"], attempts, LEAGUE["cs_rate"]),
        "runner_out_rate": _raw_rate(row["CS"], pa, LEAGUE["runner_out_rate"]),
    }
    stabilized = {
        field: stabilize_rate(value, pa if field != "cs_rate" else attempts, LEAGUE[field])
        for field, value in observed.items()
    }
    return {
        "team_id": lineup_row["team_id"],
        "player_id": lineup_row["player_id"],
        "name": lineup_row["name"],
        "slot": lineup_row["slot"],
        "expected_pa": EXPECTED_PA[lineup_row["slot"] - 1],
        "observed_pa": pa,
        "source": "Statiz 2026 batting through 2026-07-21",
        "stabilization": {"method": "beta-style league mean shrinkage", "prior_opportunities": 40},
        **stabilized,
    }


def _starter_profile(raw: dict[str, Any], identity: dict[str, Any]) -> dict[str, Any]:
    stats = raw["currentSeasonStats"]
    outs = innings_to_outs(stats["inn"])
    walks_hbp = int(stats["bb"]) + int(stats.get("hp", 0))
    batters_faced = outs + int(stats["hit"]) + walks_hbp
    mix = [
        {
            "pitch_type": PITCH_NAMES.get(PITCH_TYPES.get(item["type"], item["type"]), item["type"]),
            "usage": float(item["pit_rt"]) / 100.0,
            "velocity_kph": float(item["speed"]),
        }
        for item in raw.get("currentPitKindStats", [])
    ]
    appearances = int(stats["gameCount"])
    return {
        "starter_id": identity["player_id"],
        "team_id": identity["team_id"],
        "name": identity["name"],
        "handedness": identity["handedness"],
        "role": "established_starter" if appearances >= 4 else "unknown_starter",
        "appearances": appearances,
        "outs": outs,
        "batters_faced": batters_faced,
        "hits": int(stats["hit"]),
        "walks_hbp": walks_hbp,
        "home_runs": int(stats["hr"]),
        "strikeouts": int(stats["kk"]),
        "runs": int(stats["r"]),
        "pitch_mix": mix,
        "pitch_mix_opportunities": batters_faced,
        "source_as_of": str(stats.get("gday", "20260721")),
        "batters_faced_derivation": "outs + hits + walks + hit_by_pitch; ROE and interference unavailable",
    }


def _cycle_scope(cycle: dict[str, Any], team_id: str) -> dict[str, Any]:
    windows = {"30d": "30day", "1w": "7day", "3d": "3day"}

    def values(raw: dict[str, Any]) -> dict[str, Any]:
        counts = raw["raw"]
        pa = int(counts["AB"] + counts["BB"] + counts["HBP"] + counts["SF"])
        return {
            "traffic": {"rate": float(raw["OBP"]), "opportunities": pa},
            "damage": {"rate": float(raw["SLG"]), "opportunities": pa},
        }

    return {
        "team_id": team_id,
        "overall": {
            "season": values(cycle["season"]),
            "windows": {target: values(cycle[source]) for source, target in windows.items()},
        },
        "source_as_of": "2026-07-20 final",
    }


def index_naver_pitcher_history(paths: list[Path], target_date: str) -> dict[str, dict[str, Any]]:
    cutoff = date.fromisoformat(target_date)
    ledger = build_bullpen_ledger(paths, season=cutoff.year, cutoff=cutoff)
    history = {}
    for player_id, sample in ledger["pitchers"].items():
        recent = [
            {
                "days_ago": (cutoff - date.fromisoformat(row["game_date"])).days,
                "pitches": row["pitches"],
                "runs": row["runs"],
            }
            for row in sample["recent_appearances"]
        ]
        history[player_id] = {
            "name": sample["name"],
            "appearances": sample["appearances"],
            "save_opportunities": sample["saves"],
            "era": sample["season_era"],
            "source_date": sample["source_date"],
            "recent_appearances": sorted(recent, key=lambda row: row["days_ago"]),
        }
    return history


def _tier_code(value: Any) -> str:
    text = str(value or "").strip()
    if text.startswith("S"):
        return "S"
    if text.startswith("A"):
        return "A"
    if text.startswith("B"):
        return "B"
    return "non_core"


def build_bullpen_profile(
    team_name: str,
    team_id: str,
    context: dict[str, Any],
    preview_team: dict[str, Any],
    history: dict[str, dict[str, Any]],
    role_history: dict[str, dict[str, Any]],
    target_date: str,
) -> dict[str, Any]:
    target_day = date.fromisoformat(target_date)
    current_roster = [
        {
            "player_id": str(row["playerCode"]),
            "name": str(row["playerName"]),
        }
        for row in preview_team.get("pitcherBullpen", [])
    ]
    if history.get("schema_version") == "bullpen-ledger.v1":
        ledger = history
    else:
        ledger = _legacy_history_ledger(
            team_id=team_id,
            current_roster=current_roster,
            history=history,
            target_day=target_day,
        )
    ledger = merge_role_evidence(ledger, role_history)
    profile = build_team_bullpen_profile(
        team_id=team_id,
        current_roster=current_roster,
        ledger=ledger,
        effective_date=target_day - timedelta(days=1),
    )
    relievers = []
    for row in profile["relievers"]:
        appearances = row["appearances"]
        saves = row["save_opportunities"]
        holds = row["holds"]
        high_leverage = (
            min(appearances, saves + holds)
            if appearances is not None
            and saves is not None
            and holds is not None
            else None
        )
        recent = [
            {
                "days_ago": (
                    target_day - date.fromisoformat(appearance["game_date"])
                ).days,
                "pitches": appearance["pitches"],
                "runs": appearance["runs"],
            }
            for appearance in row["recent_appearances"]
        ]
        recent.sort(key=lambda appearance: appearance["days_ago"])
        sample = ledger["pitchers"][row["player_id"]]
        reliever = {
            "player_id": row["player_id"],
            "name": row["name"],
            "role_tier": row["role_tier"],
            "source_tier": row["source_tier"],
            "holds": holds,
            "component_quality": (
                0.8
                if row["role_tier"] == "core"
                else 0.7 if row["role_tier"] == "bridge" else 0.5
            ),
            "appearances": appearances,
            "high_leverage_appearances": high_leverage,
            "save_opportunities": saves,
            "recent_appearances": recent,
            "season_era": row["season_era"],
            "season_source_date": sample.get("source_date"),
        }
        relievers.append(reliever)
    return {
        "team_id": team_id,
        "source_status": context["bullpen"]["status"],
        "effective_date": datetime.combine(
            date.fromisoformat(target_date) - timedelta(days=1),
            datetime.max.time().replace(microsecond=0),
            tzinfo=KST,
        ).isoformat(),
        "season_profile_coverage": sum(
            row["appearances"] is not None for row in relievers
        ),
        "roster_size": len(relievers),
        "relievers": relievers,
    }


def _legacy_history_ledger(
    *,
    team_id: str,
    current_roster: list[dict[str, str]],
    history: dict[str, dict[str, Any]],
    target_day: date,
) -> dict[str, Any]:
    pitchers = {}
    for roster_row in current_roster:
        player_id = roster_row["player_id"]
        sample = history.get(player_id, {})
        recent = []
        for index, appearance in enumerate(sample.get("recent_appearances", ())):
            game_day = target_day - timedelta(days=int(appearance["days_ago"]))
            recent.append({
                "game_date": game_day.isoformat(),
                "game_id": f"legacy-{game_day.isoformat()}-{player_id}-{index}",
                "pitches": appearance.get("pitches"),
                "runs": appearance.get("runs"),
            })
        pitchers[player_id] = {
            "name": str(sample.get("name", roster_row["name"])),
            "team_id": team_id,
            "appearances": sample.get("appearances"),
            "saves": sample.get("save_opportunities"),
            "holds": sample.get("holds"),
            "season_era": sample.get("era"),
            "source_tier": "non_core",
            "source_date": sample.get("source_date"),
            "recent_appearances": recent,
            "consecutive_days": 0,
        }
    return {
        "schema_version": "bullpen-ledger.v1",
        "season": target_day.year,
        "through_date": (target_day - timedelta(days=1)).isoformat(),
        "processed_game_ids": [],
        "source_notes": {"adapter": "legacy_pitcher_history"},
        "teams": {
            team_id: {
                "latest_roster_player_ids": [
                    row["player_id"] for row in current_roster
                ],
                "roster_game_date": (target_day - timedelta(days=1)).isoformat(),
            }
        },
        "pitchers": pitchers,
    }


def _bullpen_role_history(payload: dict[str, Any]) -> dict[str, dict[str, dict[str, Any]]]:
    result: dict[str, dict[str, dict[str, Any]]] = {}
    for team_name, team in payload.get("teams", {}).items():
        roles: dict[str, dict[str, Any]] = {}
        for key in sorted(team):
            if not key.startswith("usage_"):
                continue
            for row in team[key]:
                player_id = str(
                    row.get(
                        "code",
                        row.get(
                            "pcode",
                            row.get("playerCode", row.get("player_id", "")),
                        ),
                    )
                ).strip()
                if not player_id:
                    continue
                roles[player_id] = {
                    "tier": _tier_code(row.get("tier")),
                    "holds": row.get("hld"),
                }
        result[team_name] = roles
    return result


def _naver_record_paths(repo: Path) -> list[Path]:
    paths = list((repo / "cache/model-v2-sources/naver").glob("2026-*/*/record.json"))
    paths.extend((repo / "cache").glob("model-v2-live-*/naver/**/record.json"))
    return sorted(set(paths), key=lambda item: str(item))


def _latest_bullpen_cache(repo: Path, target_date: str) -> Path:
    cutoff = date.fromisoformat(target_date)
    candidates = []
    for path in (repo / "cache").glob("team_bullpen_*_pregame.json"):
        stamp = path.name.removeprefix("team_bullpen_").removesuffix("_pregame.json")
        try:
            observed = date.fromisoformat(stamp)
        except ValueError:
            continue
        if observed < cutoff:
            candidates.append((observed, path))
    if not candidates:
        raise ValueError(f"bullpen role cache unavailable before {target_date}")
    return max(candidates, key=lambda item: item[0])[1]


def build_game_context_bundle(
    strict: dict[str, Any],
    legacy: dict[str, Any],
    factors: dict[str, Any],
) -> dict[str, Any]:
    legacy_games = {row["game_id"]: row for row in legacy["games"]}
    games = []
    for game in strict["games"]:
        park_name = legacy_games[game["game_id"]]["park"]
        try:
            park = PARKS[park_name]
            factor = factors["venues"][park["venue_id"]]
        except KeyError as error:
            raise ValueError(f"park factor unavailable: {park_name}") from error
        games.append(
            {
                "schema_version": "game-context.v1",
                "game_id": game["game_id"],
                "away_team_id": game["away_team_id"],
                "home_team_id": game["home_team_id"],
                "context": {
                    "venue_id": park["venue_id"],
                    "roof_state": park["roof_state"],
                    "first_pitch": game["scheduled_first_pitch"],
                    "park_factor": {
                        "version": "kbo-park-2024-2025-v1",
                        "effective_at": factors["effective_at"],
                        "traffic_multiplier": factor["traffic_multiplier"],
                        "xbh_multiplier": factor["xbh_multiplier"],
                        "hr_multiplier": factor["hr_multiplier"],
                    },
                    "source_timestamps": {"park_factor": factors["effective_at"]},
                    "source_hashes": [factors["content_hash"]],
                },
            }
        )
    return {
        "schema_version": "game-context-bundle.v1",
        "method": "2024-2025 regular-season venue rates shrunk toward league average",
        "games": games,
    }


def _savant_sources(repo: Path, date_root: Path) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    by_code: dict[str, dict[str, Any]] = {}
    base = _load(repo / "cache/visualbaseball/2026-07-18/prelineup/raw/visual_api_raw.json")
    for rows in base["batters"].values():
        for row in rows:
            if row.get("savant"):
                by_code[str(row["code"])] = row["savant"]
    addendum = _load(repo / "cache/visualbaseball/2026-07-21/prelineup/raw/expected_lineup_batter_addendum.json")
    for row in addendum.values():
        if row and row.get("savant"):
            by_code[str(row["code"])] = row["savant"]
    for code, savant in _load(repo / "cache/visualbaseball/2026-07-09/confirmed/raw/batter_savant_local_confirmed.json").items():
        by_code.setdefault(str(code), savant)
    add22 = _load(date_root / "sources/visual-confirmed-addendum-1745.json")["players"]
    return by_code, {str(row["player_code"]): row for row in add22.values()}


def _velocity_band(speed: float) -> str:
    if speed < 120:
        return "~120"
    if speed < 135:
        return "120~135"
    if speed < 150:
        return "135~150"
    return "150+"


def _visual_player(player: dict[str, Any], opposing_starter: dict[str, Any], savant_by_code: dict[str, Any], add22_by_code: dict[str, Any]) -> dict[str, Any] | None:
    code = player["player_id"]
    savant = savant_by_code.get(code, {})
    stuff = {row["stuff"]: [float(row["avg"]), int(row["total"])] for row in savant.get("stuffStats", [])}
    velocity = {row["label"]: [float(row["avg"]), int(row["abs"])] for row in savant.get("velocityAvg", [])}
    addendum = add22_by_code.get(code)
    if addendum:
        fallback_pitch_n = max(1, int(addendum.get("velocity_sample_sum", 0)) // max(1, len(addendum["pitch_avg_by_type"])))
        for label, avg in addendum["pitch_avg_by_type"].items():
            stuff[label] = [float(avg), stuff.get(label, [0.0, fallback_pitch_n])[1]]
        label_map = {"120미만": "~120", "120-135": "120~135", "135-150": "135~150", "150이상": "150+"}
        fallback_velocity_n = max(1, int(addendum.get("velocity_sample_sum", 0)) // 4)
        for label, avg in addendum["velocity_avg_by_band"].items():
            canonical = label_map[label]
            velocity[canonical] = [float(avg), velocity.get(canonical, [0.0, fallback_velocity_n])[1]]
    pitch_sum = pitch_weight = velocity_sum = velocity_weight = 0.0
    used_pitch_samples: set[str] = set()
    used_velocity_samples: set[str] = set()
    for item in opposing_starter.get("currentPitKindStats", []):
        weight = float(item["pit_rt"])
        pitch = PITCH_TYPES.get(item["type"], item["type"])
        if pitch in stuff:
            pitch_sum += weight * stuff[pitch][0]
            pitch_weight += weight
            used_pitch_samples.add(pitch)
        band = _velocity_band(float(item["speed"]))
        if band in velocity:
            velocity_sum += weight * velocity[band][0]
            velocity_weight += weight
            used_velocity_samples.add(band)
    if pitch_weight <= 0 or velocity_weight <= 0:
        return None
    pitch_n = sum(stuff[label][1] for label in used_pitch_samples)
    velocity_n = sum(velocity[label][1] for label in used_velocity_samples)
    if pitch_n <= 0 or velocity_n <= 0:
        return None
    return {
        "player_id": code,
        "source_player_code": code,
        "pitch_avg": pitch_sum / pitch_weight,
        "pitch_opportunities": pitch_n,
        "velocity_avg": velocity_sum / velocity_weight,
        "velocity_opportunities": velocity_n,
    }


def excluded_visual_names(payload: dict[str, Any]) -> set[str]:
    return {
        row["name"]
        for team in payload.get("teams", {}).values()
        for row in team.get("excluded_samples", [])
        if row.get("name")
    }


def _visual_bundle(strict: dict[str, Any], date_root: Path, repo: Path) -> dict[str, Any]:
    savant, add22 = _savant_sources(repo, date_root)
    sample_policy = _load(date_root / "derived/confirmed-visual-response.json")
    excluded_names = excluded_visual_names(sample_policy)
    games = []
    for game in strict["games"]:
        preview = _preview(date_root, game["game_id"])
        away_players = [
            value for row in game["away_lineup"]["players"]
            if row["name"] not in excluded_names
            if (value := _visual_player(row, preview["homeStarter"], savant, add22)) is not None
        ]
        home_players = [
            value for row in game["home_lineup"]["players"]
            if row["name"] not in excluded_names
            if (value := _visual_player(row, preview["awayStarter"], savant, add22)) is not None
        ]
        games.append(
            {
                "schema_version": "visual-response.v1",
                "game_id": game["game_id"],
                "away_team_id": game["away_team_id"],
                "home_team_id": game["home_team_id"],
                "away": {"team_id": game["away_team_id"], "players": away_players},
                "home": {"team_id": game["home_team_id"], "players": home_players},
            }
        )
    return {
        "schema_version": "visual-response-bundle.v1",
        "method": "Visual Baseball batter response weighted by opposing starter pitch usage and velocity bands",
        "sample_policy": {
            "source": "derived/confirmed-visual-response.json",
            "excluded_players": sorted(excluded_names),
        },
        "games": games,
    }


def _baseball_evidence(
    strict: dict[str, Any],
    legacy: dict[str, Any],
    statiz: dict[str, Any],
    cycles: dict[str, Any],
    date_root: Path,
    bullpen_ledger: dict[str, Any],
    bullpen_roles: dict[str, dict[str, dict[str, Any]]],
) -> dict[str, Any]:
    games = []
    rows = statiz["rows"]
    for game in strict["games"]:
        preview = _preview(date_root, game["game_id"])
        teams = []
        for side, team_name, team_id, starter_key, lineup_key in (
            ("away", preview["gameInfo"]["aName"], game["away_team_id"], "awayStarter", "away_lineup"),
            ("home", preview["gameInfo"]["hName"], game["home_team_id"], "homeStarter", "home_lineup"),
        ):
            lineup = game[lineup_key]["players"]
            profiles = [
                _hitter_profile(choose_statiz_row(rows, player["name"], team_id, player["position"]), player)
                for player in lineup
            ]
            preview_team = preview["awayTeamLineUp" if side == "away" else "homeTeamLineUp"]
            identity = game[f"{side}_starter"]
            context = legacy["team_context"][team_name]
            cycle_name = team_name if team_name in cycles["teams"] else team_id
            teams.append(
                (
                    side,
                    {
                        "hitters": {"team_id": team_id, "players": profiles},
                        "starter": {"identity": identity, "profile": _starter_profile(preview[starter_key], identity)},
                        "bullpen": build_bullpen_profile(
                            team_name,
                            team_id,
                            context,
                            preview_team,
                            bullpen_ledger,
                            bullpen_roles.get(team_name, {}),
                            legacy["game_date"],
                        ),
                        "batting_cycle": _cycle_scope(cycles["teams"][cycle_name], team_id),
                    },
                )
            )
        games.append(
            {
                "schema_version": "baseball-evidence.v1",
                "game_id": game["game_id"],
                "away_team_id": game["away_team_id"],
                "home_team_id": game["home_team_id"],
                **dict(teams),
            }
        )
    return {
        "schema_version": "baseball-evidence-bundle.v1",
        "provenance": {
            "classification": "source-backed",
            "hitter_source": statiz["source_url"],
            "hitter_statistics_through": statiz["statistics_through"],
            "starter_source": "Naver preview currentSeasonStats through 2026-07-21",
            "bullpen_source": "Naver season pitcher rows plus frozen role tiers and recent usage",
            "cycle_source": "cache/team_batting_cycle_2026-07-21_pregame.json",
        },
        "games": games,
    }


def _thresholds(strict: dict[str, Any], market: dict[str, Any]) -> dict[str, Any]:
    games = []
    for game in strict["games"]:
        raw = market["games"][game["game_id"]]
        favorite = _team_id(raw["market_favorite"])
        games.append(
            {
                "schema_version": "market-thresholds.v1",
                "game_id": game["game_id"],
                "away_team_id": game["away_team_id"],
                "home_team_id": game["home_team_id"],
                "thresholds": {
                    "full_game_total": float(raw["full_game_total"]),
                    "first_five_total": float(raw["first_five_total"]),
                    "full_game_handicap": {"team_id": favorite, "line": -1.5},
                    "side": {"team_id": favorite},
                },
                "provenance": {
                    "totals_source": "Betman",
                    "side_and_runline_source": "OddsPortal",
                    "prices_excluded_from_model": True,
                    "runline_policy": "fixed +/-1.5 only",
                },
            }
        )
    return {"schema_version": "market-thresholds-bundle.v1", "games": games}


def _fitted_contract(path: Path) -> dict[str, str]:
    payload = _load(path)
    return {
        "feature_schema_hash": payload["feature_schema_hash"],
        "parameter_hash": payload["parameter_hash"],
        "fitted_artifact_hash": _sha256(path),
    }


def build_bundle(repo: Path, date_root: Path, output: Path, fitted: Path) -> dict[str, Any]:
    generated_at = datetime.now(KST).replace(microsecond=0).isoformat()
    legacy = _load(date_root / "final-snapshot.json")
    statiz = _load(date_root / "sources/statiz-batters-through-2026-07-21.json")
    cycles = _load(repo / "cache/team_batting_cycle_2026-07-21_pregame.json")
    market = _load(date_root / "sources/market-lines.json")
    park_factors = _load(repo / "data/fitted/park-factors-2024-2025.json")
    target_day = date.fromisoformat(legacy["game_date"])
    bullpen_ledger = build_bullpen_ledger(
        _naver_record_paths(repo),
        season=target_day.year,
        cutoff=target_day,
    )
    bullpen_roles = _bullpen_role_history(
        _load(_latest_bullpen_cache(repo, legacy["game_date"]))
    )
    strict = _strict_snapshot(legacy, date_root, generated_at)
    payloads = {
        "final-snapshot.json": strict,
        "baseball-evidence.json": _baseball_evidence(
            strict,
            legacy,
            statiz,
            cycles,
            date_root,
            bullpen_ledger,
            bullpen_roles,
        ),
        "visual-response.json": _visual_bundle(strict, date_root, repo),
        "game-context.json": build_game_context_bundle(strict, legacy, park_factors),
        "thresholds.json": _thresholds(strict, market),
    }
    output.mkdir(parents=True, exist_ok=True)
    for filename, payload in payloads.items():
        _dump(output / filename, payload)
    captures = {
        "final-snapshot.json": generated_at,
        "baseball-evidence.json": generated_at,
        "visual-response.json": legacy["source_observations"]["visual_response"]["observed_at"],
        "game-context.json": generated_at,
        "thresholds.json": market["observed_at"],
    }
    kinds = {
        "final-snapshot.json": ("final", "final_snapshot"),
        "baseball-evidence.json": ("baseball-evidence", "baseball_evidence"),
        "visual-response.json": ("visual-response", "visual_response"),
        "game-context.json": ("game-context", "game_context"),
        "thresholds.json": ("market-thresholds", "market_thresholds"),
    }
    manifest = {
        "schema_version": "live-source-manifest.v1",
        "game_date": legacy["game_date"],
        "phase": "FINAL",
        "generated_at": generated_at,
        "final_snapshot_source_id": "final",
        "fitted_contract": _fitted_contract(fitted),
        "sources": [
            {
                "source_id": kinds[name][0],
                "kind": kinds[name][1],
                "path": name,
                "game_id": None,
                "captured_at": captures[name],
                "sha256": _sha256(output / name),
            }
            for name in payloads
        ],
    }
    _dump(output / "manifest.json", manifest)
    checksums = "".join(f"{_sha256(output / name).removeprefix('sha256:')}  {name}\n" for name in (*payloads, "manifest.json"))
    (output / "SHA256SUMS").write_text(checksums, encoding="ascii")
    return {"manifest": str(output / "manifest.json"), "games": len(strict["games"]), "generated_at": generated_at}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--date-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--fitted", type=Path, default=Path("data/fitted/v2-initial.json"))
    args = parser.parse_args()
    result = build_bundle(args.repo.resolve(), args.date_root.resolve(), args.output.resolve(), args.fitted.resolve())
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
