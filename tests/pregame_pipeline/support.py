from __future__ import annotations

from datetime import date, datetime
import hashlib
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
        source_records=source_records(captured_at),
        fitted_path=write_artifact(Path(root) / "fitted.json", fitted_artifact()),
    )
