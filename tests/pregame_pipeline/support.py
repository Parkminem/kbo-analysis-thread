from __future__ import annotations

from datetime import date, datetime, timedelta
import hashlib
import json
from pathlib import Path

from analysis_tools.pregame_pipeline.bundle import FrozenBundleInputs
from analysis_tools.pregame_pipeline.contracts import (
    CanonicalGame,
    CanonicalPlayer,
    CanonicalSlate,
    CanonicalStarter,
    CanonicalTeamLineup,
    SourceRecord,
)
from analysis_tools.pregame_pipeline.response import PlayerResponse
from tests.model_v2.live_test_support import (
    batting_cycle,
    bullpen_profile,
    final_lineup,
    fitted_artifact,
    hitter_profiles,
    starter_profile,
    visual_players,
    write_artifact,
)


def _player_response_map(*teams):
    responses = {}
    for team in teams:
        for player in team["players"]:
            pitch = player["pitch_responses"][0]
            velocity = player["velocity_responses"][0]
            responses[player["player_id"]] = PlayerResponse(
                player_id=player["player_id"],
                pitch_avg=float(pitch["avg"]),
                velocity_avg=float(velocity["avg"]),
                pitch_opportunities=int(pitch["opportunities"]),
                velocity_opportunities=int(velocity["opportunities"]),
                pitch_types=(str(pitch["label"]),),
                velocity_bands=(str(velocity["label"]),),
            )
    return responses


def source_records(captured_at):
    names = (
        "final",
        "baseball-evidence",
        "visual-response",
        "game-context",
        "market-thresholds",
    )
    return tuple(
        SourceRecord(
            source_kind=name,
            path=Path(f"{name}.json"),
            observed_at=captured_at,
            statistics_through=captured_at.date(),
            content_hash="sha256:" + hashlib.sha256(name.encode("ascii")).hexdigest(),
            freshness_status="fresh",
        )
        for name in names
    )


def make_minimal_bundle_inputs(game_date, root):
    game_id = game_date.replace("-", "") + "-AWAY-HOME"
    captured_at = datetime.fromisoformat(f"{game_date}T16:00:00+09:00")
    away_players = tuple(
        CanonicalPlayer(
            row["slot"], row["player_id"], row["name"], row.get("position", "UNK")
        )
        for row in final_lineup("AWAY")["players"]
    )
    home_players = tuple(
        CanonicalPlayer(
            row["slot"], row["player_id"], row["name"], row.get("position", "UNK")
        )
        for row in final_lineup("HOME")["players"]
    )
    slate = CanonicalSlate(
        date.fromisoformat(game_date),
        "FINAL",
        captured_at,
        (
            CanonicalGame(
                game_id,
                CanonicalTeamLineup("AWAY", "Away", True, away_players),
                CanonicalTeamLineup("HOME", "Home", True, home_players),
                CanonicalStarter("AWAY-SP", "Away Starter", "R"),
                CanonicalStarter("HOME-SP", "Home Starter", "L"),
                datetime.fromisoformat(f"{game_date}T18:30:00+09:00"),
                "JAMSIL",
            ),
        ),
    )
    return FrozenBundleInputs(
        final_slate=slate,
        hitter_profiles={
            row["player_id"]: row
            for team in (hitter_profiles(team_id="AWAY"), hitter_profiles(team_id="HOME"))
            for row in team["players"]
        },
        starter_profiles={
            "AWAY-SP": starter_profile("AWAY"),
            "HOME-SP": starter_profile("HOME"),
        },
        bullpen_profiles={
            "AWAY": bullpen_profile("AWAY"),
            "HOME": bullpen_profile("HOME"),
        },
        batting_cycles={
            "AWAY": batting_cycle("AWAY"),
            "HOME": batting_cycle("HOME"),
        },
        visual_responses=_player_response_map(
            visual_players(team_id="AWAY"), visual_players(team_id="HOME")
        ),
        contexts={
            game_id: {
                "venue_id": "JAMSIL",
                "roof_state": "open",
                "first_pitch": f"{game_date}T18:30:00+09:00",
            },
        },
        thresholds={
            game_id: {
                "full_game_total": 8.5,
                "first_five_total": 4.5,
                "full_game_handicap": {"team_id": "HOME", "line": -1.5},
                "side": {"team_id": "HOME"},
            },
        },
        market_authority={
            game_id: market_authority(
                captured_at=f"{game_date}T16:00:00+09:00"
            )
        },
        source_records=source_records(captured_at),
        fitted_path=write_artifact(Path(root) / "fitted.json", fitted_artifact()),
    )


def market_authority(*, captured_at):
    betman_hash = "sha256:" + "b" * 64
    oddsportal_hash = "sha256:" + "c" * 64
    return {
        "fetched_at": captured_at,
        "prices_excluded_from_model": True,
        "fields": {
            "full_game_total": {
                "source_kind": "betman",
                "content_hash": betman_hash,
            },
            "first_five_total": {
                "source_kind": "betman",
                "content_hash": betman_hash,
            },
            "full_game_handicap": {
                "source_kind": "oddsportal",
                "content_hash": oddsportal_hash,
            },
            "side": {
                "source_kind": "oddsportal",
                "content_hash": oddsportal_hash,
            },
        },
        "sources": {
            "betman": {
                "fetched_at": captured_at,
                "content_hash": betman_hash,
            },
            "oddsportal": {
                "fetched_at": captured_at,
                "content_hash": oddsportal_hash,
            },
        },
    }


def write_legacy_daily_tree(game_date, root):
    root = Path(root)
    repo = root / "repo"
    date_root = root / "review" / game_date
    game_day = date.fromisoformat(game_date)
    through = game_day - timedelta(days=1)
    captured_at = f"{game_date}T16:00:00+09:00"
    game_id = game_date.replace("-", "") + "-NC-LG"

    def write_json(path, payload):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        return path

    def naver_lineup(team_id):
        return {
            "fullLineUp": [
                {
                    "batorder": slot,
                    "playerCode": f"{team_id}-H{slot}",
                    "playerName": f"{team_id} Hitter {slot}",
                    "positionName": "우익수",
                }
                for slot in range(1, 10)
            ],
            "pitcherBullpen": [
                {
                    "playerCode": f"{team_id}-RP{slot}",
                    "playerName": f"{team_id} Reliever {slot}",
                }
                for slot in range(1, 5)
            ],
        }

    def naver_starter(team_id, hand):
        return {
            "playerInfo": {
                "pCode": f"{team_id}-SP",
                "name": f"{team_id} Starter",
                "hitType": hand,
            },
            "currentSeasonStats": {
                "inn": "66.0",
                "bb": 18,
                "hp": 2,
                "hit": 55,
                "hr": 6,
                "kk": 64,
                "r": 23,
                "gameCount": 12,
                "gday": through.strftime("%Y%m%d"),
            },
            "currentPitKindStats": [
                {"type": "FAST", "pit_rt": 60, "speed": 145},
                {"type": "SLID", "pit_rt": 40, "speed": 134},
            ],
        }

    write_json(
        date_root / "final-snapshot.json",
        {
            "snapshot_id": f"legacy-{game_id}",
            "game_date": game_date,
            "generated_at": captured_at,
            "games": [
                {
                    "game_id": game_id,
                    "away": "NC",
                    "home": "LG",
                    "park": "서울 잠실야구장",
                }
            ],
            "team_context": {
                "NC": {"bullpen": {"status": "core_fresh"}},
                "LG": {"bullpen": {"status": "core_fresh"}},
            },
            "source_observations": {
                "visual_response": {"observed_at": captured_at}
            },
        },
    )
    write_json(
        date_root / "sources" / "naver-capture" / game_id / "preview.json",
        {
            "observed_at": captured_at,
            "payload": {
                "result": {
                    "previewData": {
                        "gameInfo": {
                            "aName": "NC",
                            "hName": "LG",
                            "gtime": "18:30",
                        },
                        "awayStarter": naver_starter("NC", "우투"),
                        "homeStarter": naver_starter("LG", "좌투"),
                        "awayTeamLineUp": naver_lineup("NC"),
                        "homeTeamLineUp": naver_lineup("LG"),
                    }
                }
            },
        },
    )
    stat_rows = []
    for team_id in ("NC", "LG"):
        for slot in range(1, 10):
            stat_rows.append(
                {
                    "name": f"{team_id} Hitter {slot}",
                    "position": "RF",
                    "PA": 120,
                    "OBP": 0.34,
                    "BB": 10,
                    "SO": 24,
                    "SLG": 0.42,
                    "AVG": 0.27,
                    "2B": 12,
                    "3B": 1,
                    "HR": 6,
                    "SB": 4,
                    "CS": 1,
                    "GDP": 3,
                }
            )
    write_json(
        date_root / "sources" / "statiz-batters.json",
        {
            "observed_at": captured_at,
            "statistics_through": through.isoformat(),
            "source_url": "https://example.invalid/statiz",
            "rows": stat_rows,
        },
    )

    def cycle_team():
        scope = {
            "OBP": 0.34,
            "SLG": 0.42,
            "raw": {"AB": 90, "BB": 9, "HBP": 1, "SF": 2},
        }
        return {
            "season": scope,
            "30d": scope,
            "1w": scope,
            "3d": scope,
            "source_as_of": through.isoformat(),
        }

    write_json(
        repo / "cache" / f"team_batting_cycle_{through.isoformat()}_pregame.json",
        {
            "observed_at": captured_at,
            "statistics_through": through.isoformat(),
            "teams": {"NC": cycle_team(), "LG": cycle_team()},
        },
    )
    write_json(
        date_root / "sources" / "market-lines.json",
        {
            "observed_at": captured_at,
            "statistics_through": game_date,
            "games": {
                game_id: {
                    "market_favorite": "LG",
                    "full_game_total": 8.5,
                    "first_five_total": 4.5,
                }
            },
        },
    )
    write_json(
        repo / "data" / "fitted" / "park-factors-fixture.json",
        {
            "effective_at": f"{through.isoformat()}T12:00:00+09:00",
            "statistics_through": through.isoformat(),
            "content_hash": "sha256:" + "9" * 64,
            "version": "fixture-park-v1",
            "venues": {
                "JAMSIL": {
                    "traffic_multiplier": 1.01,
                    "xbh_multiplier": 1.02,
                    "hr_multiplier": 1.03,
                }
            },
        },
    )
    write_json(
        date_root / "derived" / "confirmed-visual-response.json",
        {
            "observed_at": captured_at,
            "statistics_through": through.isoformat(),
            "teams": {},
        },
    )
    write_json(
        repo / "cache" / "visualbaseball" / "source-backed-batters.json",
        {
            "observed_at": captured_at,
            "statistics_through": through.isoformat(),
            "batters": {
                team_id: [
                    {
                        "code": f"{team_id}-H{slot}",
                        "savant": {
                            "stuffStats": [
                                {"stuff": "포심", "avg": 0.28, "total": 80},
                                {"stuff": "슬라이더", "avg": 0.26, "total": 60},
                            ],
                            "velocityAvg": [
                                {"label": "135~150", "avg": 0.27, "abs": 90},
                                {"label": "120~135", "avg": 0.25, "abs": 50},
                            ],
                        },
                    }
                    for slot in range(1, 10)
                ]
                for team_id in ("NC", "LG")
            },
        },
    )
    write_json(
        repo / "cache" / f"team_bullpen_{through.isoformat()}_pregame.json",
        {
            "observed_at": captured_at,
            "statistics_through": through.isoformat(),
            "teams": {
                team_id: {
                    "usage_fixture": [
                        {
                            "code": f"{team_id}-RP{slot}",
                            "tier": "A" if slot == 1 else "B",
                            "hld": slot,
                        }
                        for slot in range(1, 5)
                    ]
                }
                for team_id in ("NC", "LG")
            },
        },
    )
    record_rows = {
        side: [
            {
                "name": f"{team_id} Reliever {slot}",
                "pcode": f"{team_id}-RP{slot}",
                "gameCount": 20,
                "s": 4 if slot == 1 else 0,
                "hld": slot,
                "era": 3.2,
                "bf": 12,
                "r": 0,
            }
            for slot in range(1, 5)
        ]
        for side, team_id in (("away", "NC"), ("home", "LG"))
    }
    prior_game_id = through.strftime("%Y%m%d") + "-NC-LG"
    write_json(
        repo
        / "cache"
        / "model-v2-sources"
        / "naver"
        / through.isoformat()
        / prior_game_id
        / "record.json",
        {
            "observed_at": f"{through.isoformat()}T22:00:00+09:00",
            "payload": {
                "result": {
                    "recordData": {"pitchersBoxscore": record_rows}
                }
            },
        },
    )
    fitted_path = write_artifact(
        repo / "data" / "fitted" / "v2-initial.json", fitted_artifact()
    )
    return {
        "repo": repo,
        "date_root": date_root,
        "fitted": fitted_path,
        "game_id": game_id,
    }
