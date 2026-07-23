#!/usr/bin/env python3
"""Compatibility imports for the retired daily V2 replay bundle builder."""

from __future__ import annotations

import argparse
from datetime import date, datetime
import hashlib
import json
from pathlib import Path
import sys

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
if str(REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(REPOSITORY_ROOT))

from analysis_tools.pregame_pipeline.bundle import (
    PARKS,
    PITCH_TYPES,
    FrozenBundleInputs,
    _bullpen_role_history,
    _cycle_scope,
    _hitter_profile,
    normalize_starter_profile,
    build_frozen_bundle,
    build_bullpen_profile,
    build_game_context_bundle,
    choose_statiz_row,
    excluded_visual_names,
    index_naver_pitcher_history,
    innings_to_outs,
    stabilize_rate,
)
from analysis_tools.pregame_pipeline.bullpen import build_bullpen_ledger
from analysis_tools.pregame_pipeline.contracts import (
    CanonicalGame,
    CanonicalPlayer,
    CanonicalSlate,
    CanonicalStarter,
    CanonicalTeamLineup,
    SourceRecord,
)
from analysis_tools.pregame_pipeline.prepared_cache import read_strict_json
from analysis_tools.pregame_pipeline.response import PlayerResponse


TEAM_IDS = {
    "한화": "HH",
    "KIA": "KIA",
    "NC": "NC",
    "LG": "LG",
    "SSG": "SSG",
    "롯데": "LT",
    "삼성": "SS",
    "키움": "WO",
    "두산": "OB",
    "KT": "KT",
    "kt": "KT",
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


def build_bundle(repo: Path, date_root: Path, output: Path, fitted: Path) -> dict:
    """Build through the generic frozen-bundle API from legacy daily inputs."""

    inputs = select_legacy_bundle_inputs(repo, date_root, fitted)
    result = build_frozen_bundle(inputs, output)
    manifest = read_strict_json(
        result.manifest_path, label="frozen bundle manifest"
    )
    return {
        "manifest": str(result.manifest_path),
        "games": result.game_count,
        "generated_at": str(manifest["generated_at"]),
    }


def select_legacy_bundle_inputs(
    repo: Path, date_root: Path, fitted: Path
) -> FrozenBundleInputs:
    repo = Path(repo).resolve()
    date_root = Path(date_root).resolve()
    legacy_path = date_root / "final-snapshot.json"
    legacy = read_strict_json(legacy_path, label="legacy final snapshot")
    game_date = date.fromisoformat(str(legacy["game_date"]))
    captured_at = _aware_datetime(
        legacy.get("generated_at", legacy.get("captured_at")),
        "legacy final snapshot capture",
    )

    statiz_path, statiz = _select_source(
        date_root.glob("sources/statiz-batters*.json"),
        target_date=game_date,
        label="Statiz batter source",
    )
    cycle_path, cycles = _select_source(
        (repo / "cache").glob("team_batting_cycle_*_pregame.json"),
        target_date=game_date,
        label="batting-cycle source",
        strictly_before=True,
    )
    market_path = date_root / "sources" / "market-lines.json"
    market = read_strict_json(market_path, label="market source")
    park_path, park_factors = _select_source(
        (repo / "data" / "fitted").glob("park-factors*.json"),
        target_date=game_date,
        label="park-factor source",
    )
    visual_path = date_root / "derived" / "confirmed-visual-response.json"
    visual_policy = read_strict_json(visual_path, label="visual-response source")
    visual_data_path, visual_data, savant_by_code = _visual_sources(
        repo, game_date
    )
    role_path, bullpen_roles_payload = _select_source(
        (repo / "cache").glob("team_bullpen_*_pregame.json"),
        target_date=game_date,
        label="bullpen-role source",
        strictly_before=True,
    )
    record_paths = sorted(
        (repo / "cache").glob("**/record.json"), key=lambda path: str(path)
    )
    bullpen_ledger = build_bullpen_ledger(
        record_paths, season=game_date.year, cutoff=game_date
    )
    bullpen_roles = _bullpen_role_history(bullpen_roles_payload)

    canonical_games = []
    previews = {}
    legacy_games = {}
    for legacy_game in legacy["games"]:
        game_id = str(legacy_game["game_id"])
        preview_path = _single_path(
            date_root.glob(f"sources/**/{game_id}/preview.json"),
            f"Naver preview for {game_id}",
        )
        preview = read_strict_json(
            preview_path, label=f"Naver preview for {game_id}"
        )["payload"]["result"]["previewData"]
        previews[game_id] = preview
        legacy_games[game_id] = legacy_game
        away_name = str(preview["gameInfo"]["aName"])
        home_name = str(preview["gameInfo"]["hName"])
        away_id = _team_id(away_name)
        home_id = _team_id(home_name)
        first_pitch = _aware_datetime(
            f"{game_date.isoformat()}T"
            f"{preview['gameInfo'].get('gtime', '18:30')}:00+09:00",
            f"{game_id} first pitch",
        )
        park = _park_context(legacy_game, park_factors)
        canonical_games.append(
            CanonicalGame(
                game_id=game_id,
                away=_canonical_lineup(
                    preview["awayTeamLineUp"], away_id, away_name
                ),
                home=_canonical_lineup(
                    preview["homeTeamLineUp"], home_id, home_name
                ),
                away_starter=_canonical_starter(preview["awayStarter"]),
                home_starter=_canonical_starter(preview["homeStarter"]),
                scheduled_first_pitch=first_pitch,
                venue=park["venue_id"],
            )
        )
    slate = CanonicalSlate(
        game_date=game_date,
        phase="FINAL",
        captured_at=captured_at,
        games=tuple(canonical_games),
    )

    hitter_profiles = {}
    starter_profiles = {}
    bullpen_profiles = {}
    batting_cycles = {}
    contexts = {}
    thresholds = {}
    visual_responses = {}
    statiz_through = _statistics_through(statiz)
    hitter_source = str(statiz.get("source_url", statiz_path))
    if statiz_through is not None:
        hitter_source += f" through {statiz_through.isoformat()}"
    for game in slate.games:
        preview = previews[game.game_id]
        legacy_game = legacy_games[game.game_id]
        for side, team, starter, preview_starter, preview_lineup in (
            (
                "away",
                game.away,
                game.away_starter,
                preview["awayStarter"],
                preview["awayTeamLineUp"],
            ),
            (
                "home",
                game.home,
                game.home_starter,
                preview["homeStarter"],
                preview["homeTeamLineUp"],
            ),
        ):
            del side
            for player in team.players:
                lineup_row = {
                    "team_id": team.team_id,
                    "player_id": player.player_id,
                    "name": player.name,
                    "position": player.position,
                    "slot": player.slot,
                }
                hitter_profiles[player.player_id] = _hitter_profile(
                    choose_statiz_row(
                        statiz["rows"],
                        player.name,
                        team.team_id,
                        player.position,
                    ),
                    lineup_row,
                    source=hitter_source,
                )
            identity = {
                "player_id": starter.player_id,
                "team_id": team.team_id,
                "name": starter.name,
                "handedness": starter.hand,
            }
            starter_profiles[starter.player_id] = normalize_starter_profile(
                preview_starter, identity
            )
            team_context = legacy.get("team_context", {}).get(
                team.team_name,
                {"bullpen": {"status": "source_backed"}},
            )
            bullpen_profiles[team.team_id] = build_bullpen_profile(
                team.team_name,
                team.team_id,
                team_context,
                preview_lineup,
                bullpen_ledger,
                bullpen_roles.get(team.team_name, {}),
                game_date.isoformat(),
            )
            cycle_key = (
                team.team_name
                if team.team_name in cycles["teams"]
                else team.team_id
            )
            batting_cycles[team.team_id] = _cycle_scope(
                cycles["teams"][cycle_key], team.team_id
            )
        excluded_names = excluded_visual_names(visual_policy)
        for team, opposing_starter in (
            (game.away, preview["homeStarter"]),
            (game.home, preview["awayStarter"]),
        ):
            for player in team.players:
                if player.name in excluded_names:
                    continue
                response = _visual_player_response(
                    player.player_id, opposing_starter, savant_by_code
                )
                if response is not None:
                    visual_responses[player.player_id] = response
        park = _park_context(legacy_game, park_factors)
        contexts[game.game_id] = {
            "venue_id": park["venue_id"],
            "roof_state": park["roof_state"],
            "first_pitch": game.scheduled_first_pitch.isoformat(),
            "park_factor": park["park_factor"],
            "source_timestamps": {
                "park_factor": park["park_factor"]["effective_at"]
            },
            "source_hashes": [park_factors["content_hash"]],
        }
        for key in (
            "weather",
            "defense",
            "catcher",
            "defense_estimate",
            "catcher_control_estimate",
        ):
            if key in legacy_game:
                contexts[game.game_id][key] = legacy_game[key]
        raw_market = market["games"][game.game_id]
        favorite = _team_id(str(raw_market["market_favorite"]))
        thresholds[game.game_id] = {
            "full_game_total": float(raw_market["full_game_total"]),
            "first_five_total": float(raw_market["first_five_total"]),
            "full_game_handicap": {"team_id": favorite, "line": -1.5},
            "side": {"team_id": favorite},
        }

    source_records = (
        _source_record(
            "final",
            legacy_path,
            legacy,
            fallback_observed_at=captured_at,
            fallback_statistics_through=game_date,
        ),
        _source_record(
            "baseball-evidence",
            statiz_path,
            statiz,
            fallback_observed_at=captured_at,
            fallback_statistics_through=statiz_through,
        ),
        _source_record(
            "visual-response",
            visual_data_path,
            visual_data,
            fallback_observed_at=captured_at,
        ),
        _source_record(
            "game-context",
            park_path,
            park_factors,
            fallback_observed_at=captured_at,
            fallback_statistics_through=_effective_date(park_factors),
        ),
        _source_record(
            "market-thresholds",
            market_path,
            market,
            fallback_observed_at=captured_at,
            fallback_statistics_through=game_date,
        ),
    )
    return FrozenBundleInputs(
        final_slate=slate,
        hitter_profiles=hitter_profiles,
        starter_profiles=starter_profiles,
        bullpen_profiles=bullpen_profiles,
        batting_cycles=batting_cycles,
        visual_responses=visual_responses,
        contexts=contexts,
        thresholds=thresholds,
        source_records=source_records,
        fitted_path=Path(fitted),
    )


def _canonical_lineup(raw, team_id, team_name):
    players = tuple(
        CanonicalPlayer(
            slot=int(row["batorder"]),
            player_id=str(row["playerCode"]),
            name=str(row["playerName"]),
            position=POSITION_IDS.get(
                row.get("positionName"),
                str(row.get("positionName", "UNK")),
            ),
        )
        for row in raw["fullLineUp"]
        if "batorder" in row
    )
    players = tuple(sorted(players, key=lambda player: player.slot))
    if tuple(player.slot for player in players) != tuple(range(1, 10)):
        raise ValueError(f"incomplete final lineup: {team_id}")
    return CanonicalTeamLineup(team_id, team_name, True, players)


def _canonical_starter(raw):
    info = raw["playerInfo"]
    return CanonicalStarter(
        str(info["pCode"]),
        str(info["name"]),
        "L" if str(info.get("hitType", "")).startswith("좌") else "R",
    )


def _team_id(name):
    try:
        return TEAM_IDS[name]
    except KeyError as error:
        raise ValueError(f"unknown KBO team: {name}") from error


def _park_context(legacy_game, factors):
    park_name = str(legacy_game["park"])
    try:
        park = PARKS[park_name]
        factor = factors["venues"][park["venue_id"]]
    except KeyError as error:
        raise ValueError(f"park factor unavailable: {park_name}") from error
    effective_at = str(factors["effective_at"])
    return {
        "venue_id": park["venue_id"],
        "roof_state": park["roof_state"],
        "park_factor": {
            "version": str(factors.get("version", "park-factor")),
            "effective_at": effective_at,
            "traffic_multiplier": float(factor["traffic_multiplier"]),
            "xbh_multiplier": float(factor["xbh_multiplier"]),
            "hr_multiplier": float(factor["hr_multiplier"]),
        },
    }


def _visual_sources(repo, target_date):
    candidates = []
    for path in sorted(
        (repo / "cache" / "visualbaseball").glob("**/*.json"),
        key=lambda item: str(item),
    ):
        try:
            payload = read_strict_json(path, label="visual batter source")
        except (OSError, UnicodeError, ValueError):
            continue
        batters = payload.get("batters")
        if not isinstance(batters, dict):
            continue
        through = _statistics_through(payload)
        if through is None or through > target_date:
            continue
        candidates.append(
            (through, _observed_at(payload), path, payload)
        )
    if not candidates:
        raise ValueError(
            f"visual batter source unavailable for {target_date.isoformat()}"
        )
    candidates.sort(key=lambda item: (item[0], item[1], str(item[2])))
    savant_by_code = {}
    for _through, _observed, _path, payload in candidates:
        for rows in payload["batters"].values():
            for row in rows:
                if row.get("savant"):
                    savant_by_code[str(row["code"])] = row["savant"]
    _through, _observed, path, payload = candidates[-1]
    return path, payload, savant_by_code


def _visual_player_response(player_id, opposing_starter, savant_by_code):
    savant = savant_by_code.get(player_id, {})
    stuff = {
        str(row["stuff"]): (float(row["avg"]), int(row["total"]))
        for row in savant.get("stuffStats", ())
    }
    velocity = {
        str(row["label"]): (float(row["avg"]), int(row["abs"]))
        for row in savant.get("velocityAvg", ())
    }
    pitch_sum = pitch_weight = velocity_sum = velocity_weight = 0.0
    used_pitch = set()
    used_velocity = set()
    for item in opposing_starter.get("currentPitKindStats", ()):
        weight = float(item["pit_rt"])
        pitch_type = PITCH_TYPES.get(item["type"], item["type"])
        velocity_band = _velocity_band(float(item["speed"]))
        if pitch_type in stuff:
            pitch_sum += weight * stuff[pitch_type][0]
            pitch_weight += weight
            used_pitch.add(pitch_type)
        if velocity_band in velocity:
            velocity_sum += weight * velocity[velocity_band][0]
            velocity_weight += weight
            used_velocity.add(velocity_band)
    if pitch_weight <= 0 or velocity_weight <= 0:
        return None
    pitch_opportunities = sum(stuff[key][1] for key in used_pitch)
    velocity_opportunities = sum(velocity[key][1] for key in used_velocity)
    if pitch_opportunities <= 0 or velocity_opportunities <= 0:
        return None
    return PlayerResponse(
        player_id=player_id,
        pitch_avg=pitch_sum / pitch_weight,
        velocity_avg=velocity_sum / velocity_weight,
        pitch_opportunities=pitch_opportunities,
        velocity_opportunities=velocity_opportunities,
        pitch_types=tuple(sorted(used_pitch)),
        velocity_bands=tuple(sorted(used_velocity)),
    )


def _velocity_band(speed):
    if speed < 120:
        return "~120"
    if speed < 135:
        return "120~135"
    if speed < 150:
        return "135~150"
    return "150+"


def _select_source(paths, *, target_date, label, strictly_before=False):
    candidates = []
    for path in sorted(set(paths), key=lambda item: str(item)):
        payload = read_strict_json(path, label=label)
        through = _statistics_through(payload) or _effective_date(payload)
        if through is None:
            continue
        if through < target_date or not strictly_before and through == target_date:
            candidates.append((through, _observed_at(payload), path, payload))
    if not candidates:
        raise ValueError(f"{label} unavailable for {target_date.isoformat()}")
    _through, _observed, path, payload = max(
        candidates, key=lambda item: (item[0], item[1], str(item[2]))
    )
    return path, payload


def _single_path(paths, label):
    candidates = tuple(sorted(set(paths), key=lambda item: str(item)))
    if len(candidates) != 1:
        raise ValueError(f"{label} must have exactly one source")
    return candidates[0]


def _source_record(
    source_kind,
    path,
    payload,
    *,
    fallback_observed_at,
    fallback_statistics_through=None,
):
    raw = Path(path).read_bytes()
    return SourceRecord(
        source_kind=source_kind,
        path=Path(path),
        observed_at=_observed_at(payload, fallback=fallback_observed_at),
        statistics_through=(
            _statistics_through(payload) or fallback_statistics_through
        ),
        content_hash="sha256:" + hashlib.sha256(raw).hexdigest(),
        freshness_status="fresh",
    )


def _statistics_through(payload):
    value = payload.get(
        "statistics_through", payload.get("through_date")
    )
    return _date_value(value) if value not in (None, "") else None


def _effective_date(payload):
    value = payload.get("effective_at", payload.get("effective_date"))
    return _date_value(value) if value not in (None, "") else None


def _date_value(value):
    text = str(value)
    if len(text) >= 8 and text[:8].isdigit():
        text = f"{text[:4]}-{text[4:6]}-{text[6:8]}{text[8:]}"
    return date.fromisoformat(text[:10])


def _observed_at(payload, fallback=None):
    for key in (
        "observed_at",
        "captured_at",
        "generated_at",
        "fetched_at",
        "effective_at",
    ):
        if payload.get(key):
            return _aware_datetime(payload[key], key)
    if fallback is not None:
        return fallback
    raise ValueError("source observed_at metadata is required")


def _aware_datetime(value, label):
    parsed = datetime.fromisoformat(str(value))
    if parsed.tzinfo is None:
        raise ValueError(f"{label} must be timezone-aware")
    return parsed


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--date-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--fitted", type=Path, default=Path("data/fitted/v2-initial.json"))
    args = parser.parse_args()
    print(
        "Deprecated: use tools/pregame_pipeline.py finalize",
        file=sys.stderr,
    )
    result = build_bundle(
        args.repo.resolve(), args.date_root.resolve(), args.output.resolve(), args.fitted.resolve()
    )
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
