from __future__ import annotations

from collections.abc import Mapping
import copy
from datetime import date, datetime, timedelta
import math
from pathlib import Path
import re

from .prepared_cache import atomic_replace, canonical_json_bytes, read_strict_json


def optional_nonnegative_int(value):
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, bool):
        raise ValueError("bullpen numeric field must be numeric")
    parsed = int(value)
    if parsed < 0:
        raise ValueError("bullpen numeric field must be nonnegative")
    return parsed


def optional_nonnegative_float(value):
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, bool):
        raise ValueError("bullpen numeric field must be numeric")
    parsed = float(value)
    if not math.isfinite(parsed) or parsed < 0:
        raise ValueError("bullpen numeric field must be nonnegative")
    return parsed


def role_tier(source_tier):
    if source_tier in {"S", "A"}:
        return "core"
    if source_tier == "B":
        return "bridge"
    return "middle"


def build_bullpen_ledger(record_paths, *, season, cutoff):
    pitchers = {}
    teams = {}
    seen_games = set()
    issues = []
    for path in sorted(record_paths, key=lambda item: str(item)):
        game_id = path.parent.name
        match = re.match(
            r"^(?P<day>\d{8})-(?P<away>[A-Z0-9]+)-(?P<home>[A-Z0-9]+)",
            game_id,
        )
        if match is None or game_id in seen_games:
            continue
        game_day = datetime.strptime(match.group("day"), "%Y%m%d").date()
        if game_day.year != season or game_day >= cutoff:
            continue
        try:
            payload = read_strict_json(path)
        except (OSError, UnicodeError, ValueError) as error:
            issues.append({
                "game_id": game_id,
                "source": path.name,
                "reason": (
                    "unreadable_record"
                    if isinstance(error, OSError)
                    else "malformed_record"
                ),
            })
            continue
        try:
            game_pitchers, game_teams = _parse_game_record(
                payload,
                game_id=game_id,
                game_day=game_day,
                away_team_id=match.group("away"),
                home_team_id=match.group("home"),
                cutoff=cutoff,
            )
        except (KeyError, TypeError, ValueError, OverflowError):
            issues.append({
                "game_id": game_id,
                "source": path.name,
                "reason": "malformed_record",
            })
            continue
        _merge_game_state(
            pitchers,
            teams,
            game_pitchers=game_pitchers,
            game_teams=game_teams,
        )
        seen_games.add(game_id)
        issues = [
            issue
            for issue in issues
            if issue["game_id"] != game_id
        ]
    for item in pitchers.values():
        item["recent_appearances"].sort(
            key=lambda row: (row["game_date"], row["game_id"])
        )
        dates = [date.fromisoformat(row["game_date"]) for row in item["recent_appearances"]]
        item["consecutive_days"] = _trailing_consecutive_days(dates)
    return {
        "schema_version": "bullpen-ledger.v1",
        "season": season,
        "through_date": (cutoff - timedelta(days=1)).isoformat(),
        "processed_game_ids": sorted(seen_games),
        "source_notes": {
            "pitch_count_field": "Naver pitchersBoxscore.bf",
            "blank_numeric_policy": "null_at_collection_boundary",
            "issues": issues,
        },
        "teams": teams,
        "pitchers": pitchers,
    }


def _trailing_consecutive_days(days):
    unique = sorted(set(days))
    if not unique:
        return 0
    count = 1
    for newer, older in zip(reversed(unique), reversed(unique[:-1])):
        if newer - older != timedelta(days=1):
            break
        count += 1
    return count


def _parse_game_record(
    payload,
    *,
    game_id,
    game_day,
    away_team_id,
    home_team_id,
    cutoff,
):
    if not isinstance(payload, Mapping):
        raise ValueError("bullpen record must be an object")
    envelope = payload.get("payload", payload)
    if not isinstance(envelope, Mapping):
        raise ValueError("bullpen record payload must be an object")
    result = envelope.get("result")
    if not isinstance(result, Mapping):
        raise ValueError("bullpen record result must be an object")
    record = result.get("recordData")
    if not isinstance(record, Mapping) or not record:
        raise ValueError("bullpen recordData must be a nonempty object")
    boxes = record.get("pitchersBoxscore")
    if not isinstance(boxes, Mapping) or not boxes:
        raise ValueError(
            "bullpen pitchersBoxscore must be a nonempty object"
        )

    pitchers = {}
    teams = {}
    valid_rows = 0
    for side, team_id in (
        ("away", away_team_id),
        ("home", home_team_id),
    ):
        rows = boxes.get(side)
        if not isinstance(rows, list):
            raise ValueError(
                f"bullpen pitchersBoxscore.{side} must be a list"
            )
        roster = []
        for row in rows:
            if not isinstance(row, Mapping):
                raise ValueError("bullpen pitcher row must be an object")
            player_id = str(row.get("pcode", "")).strip()
            if not player_id:
                continue
            valid_rows += 1
            appearances = optional_nonnegative_int(
                row.get("gameCount")
            )
            saves = optional_nonnegative_int(row.get("s"))
            holds = optional_nonnegative_int(row.get("hld"))
            era = optional_nonnegative_float(row.get("era"))
            pitches = optional_nonnegative_int(row.get("bf"))
            runs = optional_nonnegative_int(row.get("r"))
            roster.append(player_id)
            item = {
                "name": str(row.get("name", player_id)),
                "team_id": team_id,
                "appearances": appearances,
                "saves": saves,
                "holds": holds,
                "season_era": era,
                "source_tier": "non_core",
                "source_date": game_day.isoformat(),
                "recent_appearances": [],
            }
            if pitches is not None and (cutoff - game_day).days <= 7:
                item["recent_appearances"].append({
                    "game_date": game_day.isoformat(),
                    "game_id": game_id,
                    "pitches": pitches,
                    "runs": runs,
                })
            pitchers[player_id] = item
        teams[team_id] = {
            "latest_roster_player_ids": roster,
            "roster_game_date": game_day.isoformat(),
        }
    if valid_rows == 0:
        raise ValueError("bullpen record contains no pitcher rows")
    return pitchers, teams


def _merge_game_state(
    pitchers,
    teams,
    *,
    game_pitchers,
    game_teams,
):
    for team_id, row in game_teams.items():
        previous = teams.get(team_id)
        if (
            previous is None
            or row["roster_game_date"]
            >= previous["roster_game_date"]
        ):
            teams[team_id] = copy.deepcopy(row)
    for player_id, row in game_pitchers.items():
        previous = pitchers.get(player_id)
        if previous is None:
            pitchers[player_id] = copy.deepcopy(row)
            continue
        recent = {
            (
                appearance["game_date"],
                appearance.get("game_id", ""),
            ): copy.deepcopy(appearance)
            for appearance in (
                *previous.get("recent_appearances", ()),
                *row.get("recent_appearances", ()),
            )
        }
        replacement = (
            copy.deepcopy(row)
            if (row.get("source_date") or "")
            >= (previous.get("source_date") or "")
            else copy.deepcopy(previous)
        )
        replacement["recent_appearances"] = [
            recent[key] for key in sorted(recent)
        ]
        pitchers[player_id] = replacement


def update_bullpen_ledger(existing, record_paths, *, cutoff):
    processed = set(existing.get("processed_game_ids", ()))
    new_paths = tuple(
        path for path in record_paths if path.parent.name not in processed
    )
    if not new_paths:
        return copy.deepcopy(existing)
    delta = build_bullpen_ledger(
        new_paths, season=int(existing["season"]), cutoff=cutoff
    )
    return _merge_ledgers(existing, delta)


def _merge_ledgers(existing, delta):
    merged = copy.deepcopy(existing)
    merged["through_date"] = max(
        existing["through_date"], delta["through_date"]
    )
    merged["processed_game_ids"] = sorted(
        set(existing.get("processed_game_ids", ()))
        | set(delta.get("processed_game_ids", ()))
    )
    corrected_game_ids = set(delta.get("processed_game_ids", ()))
    issues = {
        (row["game_id"], row["source"], row["reason"]): copy.deepcopy(row)
        for row in (
            *(
                row
                for row in existing.get(
                    "source_notes", {}
                ).get("issues", ())
                if row.get("game_id") not in corrected_game_ids
            ),
            *delta.get("source_notes", {}).get("issues", ()),
        )
    }
    merged.setdefault("source_notes", {})["issues"] = [
        issues[key] for key in sorted(issues)
    ]
    for team_id, row in delta["teams"].items():
        previous = merged["teams"].get(team_id)
        if previous is None or row["roster_game_date"] >= previous["roster_game_date"]:
            merged["teams"][team_id] = copy.deepcopy(row)
    for player_id, row in delta["pitchers"].items():
        previous = merged["pitchers"].get(player_id)
        if previous is None:
            merged["pitchers"][player_id] = copy.deepcopy(row)
            continue
        recent = {
            (
                appearance["game_date"],
                appearance.get("game_id", ""),
            ): appearance
            for appearance in (
                *previous.get("recent_appearances", ()),
                *row.get("recent_appearances", ()),
            )
        }
        if (row.get("source_date") or "") >= (previous.get("source_date") or ""):
            replacement = copy.deepcopy(row)
        else:
            replacement = copy.deepcopy(previous)
        replacement["recent_appearances"] = [
            recent[key] for key in sorted(recent)
        ]
        replacement["consecutive_days"] = _trailing_consecutive_days(
            [date.fromisoformat(key[0]) for key in recent]
        )
        merged["pitchers"][player_id] = replacement
    return merged


def write_bullpen_ledger(repo_root, ledger):
    path = (
        Path(repo_root) / "cache" / "pregame" / "shared"
        / f"bullpen-ledger-{int(ledger['season'])}.json"
    )
    atomic_replace(path, canonical_json_bytes(ledger))
    return path


def build_team_bullpen_profile(
    *, team_id, current_roster, ledger, effective_date
):
    if current_roster:
        player_ids = tuple(str(row["player_id"]) for row in current_roster)
        roster_source = "current_preview"
    else:
        player_ids = tuple(
            ledger["teams"].get(team_id, {}).get(
                "latest_roster_player_ids", ()
            )
        )
        roster_source = "latest_official"
    relievers = []
    for player_id in player_ids:
        sample = ledger["pitchers"].get(player_id)
        if sample is None:
            continue
        source_tier = sample.get("source_tier", "non_core")
        relievers.append({
            "player_id": player_id,
            "name": sample["name"],
            "role_tier": role_tier(source_tier),
            "source_tier": source_tier,
            "appearances": sample["appearances"],
            "save_opportunities": sample["saves"],
            "holds": sample["holds"],
            "season_era": sample.get("season_era"),
            "recent_appearances": list(sample["recent_appearances"]),
            "consecutive_days": int(sample.get("consecutive_days", 0)),
        })
    if not relievers:
        raise ValueError(f"bullpen evidence unavailable: {team_id}")
    return {
        "team_id": team_id,
        "effective_date": effective_date.isoformat(),
        "roster_source": roster_source,
        "roster_size": len(relievers),
        "relievers": relievers,
    }


def merge_role_evidence(ledger, roles_by_player_id):
    merged = copy.deepcopy(ledger)
    for player_id, role in roles_by_player_id.items():
        pitcher = merged["pitchers"].get(str(player_id))
        if pitcher is None:
            continue
        pitcher["source_tier"] = str(role.get("tier", "non_core"))
        holds = optional_nonnegative_int(role.get("holds", role.get("hld")))
        if holds is not None:
            pitcher["holds"] = holds
    return merged
