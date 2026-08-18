#!/usr/bin/env python3
"""Build a strict V2 replay bundle from a frozen daily review snapshot."""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import math
from pathlib import Path
import re
import sys
from typing import Any


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
if str(REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(REPOSITORY_ROOT))

from analysis_tools.model_v2.sources import (
    MAX_ENVELOPE_BYTES,
    NORMALIZED_SCHEMA_VERSION,
    NORMALIZER_REVISION,
    SourceValidationError,
    baseball_innings_to_outs,
    canonical_json_hash,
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
_CANONICAL_GAME_ID = re.compile(
    r"^(?P<date>\d{8})-(?P<away>[A-Z0-9]+)-(?P<home>[A-Z0-9]+)(?:-G(?P<game>[12]))?$"
)
_CANONICAL_HASH = re.compile(r"^sha256:[0-9a-f]{64}$")


def innings_to_outs(value: str | float | int) -> int:
    normalized = str(value) if type(value) is float else value
    try:
        return baseball_innings_to_outs(normalized)
    except SourceValidationError as error:
        raise ValueError(f"invalid baseball innings: {value}") from error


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


def _starter_profile(
    raw: dict[str, Any],
    identity: dict[str, Any],
    history: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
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
    profile = {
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
    exit_fields = (
        "exit_opportunities",
        "exit_before_4",
        "exit_before_5",
        "exit_before_6",
    )
    if history is not None and all(field in history for field in exit_fields):
        values = [history[field] for field in exit_fields]
        opportunities, *counts = values
        if (
            all(type(value) is int for value in values)
            and 0 < opportunities <= appearances
            and 0 <= counts[0] <= counts[1] <= counts[2] <= opportunities
        ):
            profile.update(dict(zip(exit_fields, values)))
    return profile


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


def _history_nonnegative_int(value: Any, field: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"invalid Naver pitcher {field}")
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError) as error:
        raise ValueError(f"invalid Naver pitcher {field}") from error
    if parsed < 0 or (isinstance(value, float) and value != parsed):
        raise ValueError(f"invalid Naver pitcher {field}")
    return parsed


@dataclass(frozen=True)
class _HistoryCandidate:
    path: Path
    game_id: str
    game_day: date
    fetched_at: datetime
    boxes: Mapping[str, Any]
    starters: tuple[tuple[str, int], tuple[str, int]]


def _unique_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _load_history_envelope(path: Path) -> Mapping[str, Any]:
    with path.open("rb") as source:
        raw = source.read(MAX_ENVELOPE_BYTES + 1)
    if len(raw) > MAX_ENVELOPE_BYTES:
        raise ValueError("Naver record envelope exceeds the size limit")
    payload = json.loads(
        raw.decode("utf-8"),
        object_pairs_hook=_unique_json_object,
    )
    if not isinstance(payload, Mapping):
        raise ValueError("Naver record payload is invalid")
    return payload


def _validate_current_envelope(payload: Mapping[str, Any]) -> None:
    payload_hash = payload.get("payload_hash")
    normalized_hash = payload.get("normalized_hash")
    schema_version = payload.get("normalized_schema_version")
    normalizer_revision = payload.get("normalizer_revision")
    if (
        type(payload_hash) is not str
        or _CANONICAL_HASH.fullmatch(payload_hash) is None
        or type(normalized_hash) is not str
        or _CANONICAL_HASH.fullmatch(normalized_hash) is None
    ):
        raise ValueError("Naver record envelope hash is invalid")
    if (
        type(schema_version) is not str
        or schema_version != NORMALIZED_SCHEMA_VERSION
        or type(normalizer_revision) is not str
        or normalizer_revision != NORMALIZER_REVISION
    ):
        raise ValueError("Naver record normalized semantics are unsupported")
    if "payload" not in payload or "normalized" not in payload:
        raise ValueError("Naver record envelope evidence is missing")
    if canonical_json_hash(payload["payload"]) != payload_hash:
        raise ValueError("Naver record payload hash mismatch")
    normalized_identity = {
        "normalized_schema_version": schema_version,
        "normalizer_revision": normalizer_revision,
        "rows": payload["normalized"],
    }
    if canonical_json_hash(normalized_identity) != normalized_hash:
        raise ValueError("Naver record normalized hash mismatch")


def _history_candidate(path: Path) -> _HistoryCandidate:
    payload = _load_history_envelope(path)
    _validate_current_envelope(payload)
    normalized = payload.get("normalized")
    if (
        not isinstance(normalized, Sequence)
        or isinstance(normalized, (str, bytes, bytearray))
        or len(normalized) != 1
        or not isinstance(normalized[0], Mapping)
    ):
        raise ValueError("Naver normalized game record is invalid")
    normalized_game = normalized[0]
    if normalized_game.get("regular_season") is not True:
        raise ValueError("Naver normalized game is not regular season")
    if normalized_game.get("completion_status") != "final":
        raise ValueError("Naver normalized game is not final")
    game_id = normalized_game.get("game_id")
    match = (
        _CANONICAL_GAME_ID.fullmatch(game_id)
        if isinstance(game_id, str)
        else None
    )
    if match is None:
        raise ValueError("Naver normalized game ID is invalid")
    try:
        game_day = datetime.strptime(match["date"], "%Y%m%d").date()
        fetched_at = datetime.fromisoformat(str(payload.get("fetched_at")))
    except ValueError as error:
        raise ValueError("Naver normalized game date or capture time is invalid") from error
    if fetched_at.utcoffset() is None:
        raise ValueError("Naver capture time must be timezone-aware")

    normalized_pitchers = normalized_game.get("pitcher_appearances")
    if not isinstance(normalized_pitchers, Sequence) or isinstance(
        normalized_pitchers, (str, bytes, bytearray)
    ):
        raise ValueError("Naver normalized pitcher appearances are invalid")
    starters = []
    for team_id in (match["away"], match["home"]):
        matches = [
            row
            for row in normalized_pitchers
            if isinstance(row, Mapping)
            and row.get("team_id") == team_id
            and row.get("starter") is True
        ]
        if len(matches) != 1:
            raise ValueError("Naver normalized starter contract is invalid")
        starter = matches[0]
        player_id = starter.get("source_player_id")
        outs = starter.get("outs")
        if not isinstance(player_id, str) or not player_id.strip():
            raise ValueError("Naver normalized starter ID is invalid")
        if type(outs) is not int or outs < 0:
            raise ValueError("Naver normalized starter outs are invalid")
        starters.append((player_id.strip(), outs))

    envelope = payload.get("payload", payload)
    if not isinstance(envelope, Mapping):
        raise ValueError("Naver record envelope is invalid")
    result = envelope.get("result")
    if not isinstance(result, Mapping):
        raise ValueError("Naver record result is invalid")
    record = result.get("recordData")
    if not isinstance(record, Mapping):
        raise ValueError("Naver record data is invalid")
    boxes = record.get("pitchersBoxscore")
    if not isinstance(boxes, Mapping):
        raise ValueError("Naver pitcher boxscore is unavailable")
    seen_pitchers = set()
    for side_index, side in enumerate(("away", "home")):
        rows = boxes.get(side)
        if (
            not isinstance(rows, Sequence)
            or isinstance(rows, (str, bytes, bytearray))
            or not rows
        ):
            raise ValueError(f"Naver {side} pitcher boxscore is invalid")
        for index, row in enumerate(rows):
            if not isinstance(row, Mapping):
                raise ValueError(f"Naver {side} pitcher row is invalid")
            player_id = str(row.get("pcode", "")).strip()
            if not player_id:
                raise ValueError(f"Naver {side} pitcher ID is invalid")
            if player_id in seen_pitchers:
                raise ValueError("duplicate Naver pitcher appearance")
            seen_pitchers.add(player_id)
            era_raw = row.get("era")
            era = None if era_raw in (None, "") else float(era_raw)
            if era is not None and not math.isfinite(era):
                raise ValueError("Naver pitcher ERA is invalid")
            outs = innings_to_outs(row.get("inn")) if index == 0 else None
            _history_nonnegative_int(row.get("gameCount", 0), "gameCount")
            _history_nonnegative_int(row.get("s", 0), "saves")
            _history_nonnegative_int(row.get("bf", 0), "pitches")
            _history_nonnegative_int(row.get("r", 0), "runs")
            if index == 0 and (player_id, outs) != starters[side_index]:
                raise ValueError("raw and normalized Naver starters disagree")
    return _HistoryCandidate(
        path=path,
        game_id=game_id,
        game_day=game_day,
        fetched_at=fetched_at,
        boxes=boxes,
        starters=(starters[0], starters[1]),
    )


def _history_game_order(candidate: _HistoryCandidate) -> tuple[Any, ...]:
    match = _CANONICAL_GAME_ID.fullmatch(candidate.game_id)
    assert match is not None
    game_number = int(match["game"] or 0)
    return (
        candidate.game_day,
        game_number,
        candidate.game_id,
        candidate.fetched_at,
        str(candidate.path),
    )


def index_naver_pitcher_history(paths: list[Path], target_date: str) -> dict[str, dict[str, Any]]:
    cutoff = date.fromisoformat(target_date)
    candidates: dict[str, list[_HistoryCandidate]] = {}
    for path in paths:
        try:
            candidate = _history_candidate(path)
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            continue
        if candidate.game_day.year != cutoff.year or candidate.game_day >= cutoff:
            continue
        candidates.setdefault(candidate.game_id, []).append(candidate)

    history: dict[str, dict[str, Any]] = {}
    reconciled = []
    for snapshots in candidates.values():
        selected = max(
            snapshots,
            key=lambda item: (item.fetched_at, str(item.path)),
        )
        stable_starters = tuple(
            next(iter(signatures)) if len(signatures) == 1 else None
            for side_index in range(2)
            for signatures in (
                {snapshot.starters[side_index] for snapshot in snapshots},
            )
        )
        reconciled.append((selected, stable_starters))

    for selected, stable_starters in sorted(
        reconciled, key=lambda item: _history_game_order(item[0])
    ):
        game_day = selected.game_day
        boxes = selected.boxes
        for side_index, side in enumerate(("away", "home")):
            for index, row in enumerate(boxes[side]):
                player_id = str(row.get("pcode", "")).strip()
                item = history.setdefault(
                    player_id,
                    {
                        "name": row.get("name", player_id),
                        "appearances": 0,
                        "save_opportunities": 0,
                        "era": None,
                        "source_date": None,
                        "source_game_id": None,
                        "source_fetched_at": None,
                        "recent_appearances": [],
                    },
                )
                item.update(
                    {
                        "name": row.get("name", item["name"]),
                        "appearances": max(0, int(row.get("gameCount", 0))),
                        "save_opportunities": max(0, int(row.get("s", 0))),
                        "era": float(row["era"]) if row.get("era") not in (None, "") else None,
                        "source_date": game_day.isoformat(),
                        "source_game_id": selected.game_id,
                        "source_fetched_at": selected.fetched_at.isoformat(),
                    }
                )
                days_ago = (cutoff - game_day).days
                if 1 <= days_ago <= 7:
                    item["recent_appearances"].append(
                        {
                            "days_ago": days_ago,
                            "pitches": max(0, int(row.get("bf", 0))),
                            "runs": max(0, int(row.get("r", 0))),
                        }
                    )
            stable_starter = stable_starters[side_index]
            if stable_starter is not None:
                player_id, outs = stable_starter
                item = history[player_id]
                item.setdefault("exit_opportunities", 0)
                item.setdefault("exit_before_4", 0)
                item.setdefault("exit_before_5", 0)
                item.setdefault("exit_before_6", 0)
                item["exit_opportunities"] += 1
                item["exit_before_4"] += int(outs < 12)
                item["exit_before_5"] += int(outs < 15)
                item["exit_before_6"] += int(outs < 18)
    for item in history.values():
        item["recent_appearances"].sort(key=lambda row: row["days_ago"])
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
    latest_roles = {
        row["name"]: _tier_code(row.get("tier"))
        for row in context["bullpen"].get("latest_usage", [])
    }
    relievers = []
    for roster_row in preview_team.get("pitcherBullpen", []):
        name = roster_row["playerName"]
        player_id = str(roster_row["playerCode"])
        sample = history.get(player_id)
        role_sample = role_history.get(name, {})
        source_tier = latest_roles.get(name) or _tier_code(role_sample.get("tier"))
        if source_tier == "non_core" and sample and sample.get("save_opportunities", 0) >= 10:
            source_tier = "S"
        role_tier = "core" if source_tier in {"S", "A"} else "bridge" if source_tier == "B" else "middle"
        holds = max(0, int(role_sample.get("holds", role_sample.get("hld", 0))))
        reliever = {
            "player_id": player_id,
            "name": name,
            "role_tier": role_tier,
            "source_tier": source_tier,
            "holds": holds,
            "component_quality": 0.8 if role_tier == "core" else 0.7 if role_tier == "bridge" else 0.5,
        }
        if sample is not None:
            appearances = max(0, int(sample["appearances"]))
            saves = max(0, int(sample.get("save_opportunities", 0)))
            reliever.update(
                {
                    "appearances": appearances,
                    "high_leverage_appearances": min(appearances, saves + holds),
                    "save_opportunities": saves,
                    "recent_appearances": list(sample.get("recent_appearances", [])),
                    "season_era": sample.get("era"),
                    "season_source_date": sample.get("source_date"),
                }
            )
        relievers.append(reliever)
    if not relievers:
        raise ValueError(f"bullpen evidence unavailable: {team_name}")
    return {
        "team_id": team_id,
        "source_status": context["bullpen"]["status"],
        "effective_date": datetime.combine(
            date.fromisoformat(target_date) - timedelta(days=1),
            datetime.max.time().replace(microsecond=0),
            tzinfo=KST,
        ).isoformat(),
        "season_profile_coverage": sum("appearances" in row for row in relievers),
        "roster_size": len(relievers),
        "relievers": relievers,
    }


def _bullpen_role_history(payload: dict[str, Any]) -> dict[str, dict[str, dict[str, Any]]]:
    result: dict[str, dict[str, dict[str, Any]]] = {}
    for team_name, team in payload.get("teams", {}).items():
        roles: dict[str, dict[str, Any]] = {}
        for key in sorted(team):
            if not key.startswith("usage_"):
                continue
            for row in team[key]:
                roles[row["name"]] = {
                    "tier": row.get("tier"),
                    "holds": int(row.get("hld", 0)),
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
    bullpen_history: dict[str, dict[str, Any]],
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
                        "starter": {
                            "identity": identity,
                            "profile": _starter_profile(
                                preview[starter_key],
                                identity,
                                bullpen_history.get(identity["player_id"]),
                            ),
                        },
                        "bullpen": build_bullpen_profile(
                            team_name,
                            team_id,
                            context,
                            preview_team,
                            bullpen_history,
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
            "starter_source": "Naver preview currentSeasonStats plus pregame pitcher boxscore history through 2026-07-21",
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
    bullpen_history = index_naver_pitcher_history(
        _naver_record_paths(repo), legacy["game_date"]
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
            bullpen_history,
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
