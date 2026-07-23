from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime
from typing import Any

from .contracts import (
    CanonicalGame,
    CanonicalPlayer,
    CanonicalSlate,
    CanonicalStarter,
    CanonicalTeamLineup,
    GameDelta,
    SlateDelta,
)

TEAM_IDS = {
    "한화": "HH", "KIA": "KIA", "NC": "NC", "LG": "LG", "SSG": "SSG",
    "롯데": "LT", "삼성": "SS", "키움": "WO", "두산": "OB", "KT": "KT",
    "kt": "KT",
}
POSITION_IDS = {
    "지명타자": "DH", "포수": "C", "1루수": "1B", "2루수": "2B",
    "3루수": "3B", "유격수": "SS", "좌익수": "LF", "중견수": "CF",
    "우익수": "RF",
}


def normalize_lineup_document(
    value: Mapping[str, Any],
    *,
    game_date: date,
    phase: str,
    starter_fallbacks: Mapping[str, Mapping[str, Any]] | None = None,
) -> CanonicalSlate:
    if str(value.get("game_date")) != game_date.isoformat():
        raise ValueError("lineup game_date does not match requested date")
    canonical_phase = phase.upper()
    if canonical_phase not in {"EXPECTED", "FINAL"}:
        raise ValueError("phase must be EXPECTED or FINAL")
    captured_at = datetime.fromisoformat(
        str(value.get("captured_at", value.get("generated_at")))
    )
    if captured_at.utcoffset() is None:
        raise ValueError("captured_at must be timezone-aware")
    lineup_index = value.get("lineups", {})
    games = tuple(
        _normalize_game(
            row,
            canonical_phase,
            lineup_index,
            game_date,
            (starter_fallbacks or {}).get(str(row.get("game_id")), {}),
        )
        for row in value["games"]
    )
    game_ids = [game.game_id for game in games]
    if len(game_ids) != len(set(game_ids)):
        raise ValueError("game IDs must be unique")
    return CanonicalSlate(game_date, canonical_phase, captured_at, games)


def diff_lineups(expected: CanonicalSlate, final: CanonicalSlate) -> SlateDelta:
    expected_games = {game.game_id: game for game in expected.games}
    rows = {}
    for game in final.games:
        previous = expected_games.get(game.game_id)
        if previous is None:
            rows[game.game_id] = GameDelta(
                game.game_id,
                tuple(player.player_id for side in (game.away, game.home) for player in side.players),
                (),
                (),
                True,
                True,
            )
            continue
        old = _slot_map(previous)
        new = _slot_map(game)
        added = tuple(sorted(set(new) - set(old)))
        removed = tuple(sorted(set(old) - set(new)))
        reordered = tuple(sorted(
            player_id for player_id in set(old) & set(new) if old[player_id] != new[player_id]
        ))
        starter_changed = (
            previous.away_starter.player_id != game.away_starter.player_id
            or previous.home_starter.player_id != game.home_starter.player_id
        )
        rows[game.game_id] = GameDelta(
            game.game_id, added, removed, reordered, starter_changed, starter_changed
        )
    return SlateDelta(rows)


def _text(value: Any, label: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError(f"{label} must be non-empty")
    return text


def _normalize_starter(raw: Mapping[str, Any], label: str) -> CanonicalStarter:
    if not isinstance(raw, Mapping):
        raise ValueError(f"{label} is unavailable")
    hand = _text(raw.get("hand", raw.get("handedness")), f"{label}.hand").upper()
    if hand not in {"L", "R"}:
        raise ValueError(f"{label}.hand must be L or R")
    return CanonicalStarter(
        _text(raw.get("player_id"), f"{label}.player_id"),
        _text(raw.get("name"), f"{label}.name"),
        hand,
    )


def _normalize_team(
    *,
    team_name: str,
    rows: Sequence[Mapping[str, Any]],
    phase: str,
) -> CanonicalTeamLineup:
    players = tuple(sorted(
        (
            CanonicalPlayer(
                int(row["slot"]),
                _text(row.get("player_id"), f"{team_name}.player_id"),
                _text(row.get("name"), f"{team_name}.name"),
                POSITION_IDS.get(
                    _text(row.get("position"), f"{team_name}.position"),
                    _text(row.get("position"), f"{team_name}.position"),
                ),
                str(row["bats"]).upper() if row.get("bats") else None,
            )
            for row in rows
        ),
        key=lambda player: player.slot,
    ))
    if tuple(player.slot for player in players) != tuple(range(1, 10)):
        raise ValueError(f"{team_name}: slots must be exactly 1 through 9")
    player_ids = tuple(player.player_id for player in players)
    if len(set(player_ids)) != 9:
        raise ValueError(f"{team_name}: player IDs must be unique")
    return CanonicalTeamLineup(
        TEAM_IDS.get(team_name, team_name),
        team_name,
        phase == "FINAL",
        players,
    )


def _normalize_game(
    raw: Mapping[str, Any],
    phase: str,
    lineup_index: Mapping[str, Any],
    game_date: date,
    starter_fallback: Mapping[str, Any],
) -> CanonicalGame:
    away_name = _text(raw.get("away"), "away team")
    home_name = _text(raw.get("home"), "home team")
    away_rows = raw.get("away_lineup")
    home_rows = raw.get("home_lineup")
    if away_rows is None:
        away_rows = lineup_index[away_name]["players"]
    if home_rows is None:
        home_rows = lineup_index[home_name]["players"]
    first_pitch = raw.get("scheduled_first_pitch")
    if first_pitch is None and raw.get("first_pitch"):
        first_pitch = f"{game_date.isoformat()}T{raw['first_pitch']}:00+09:00"
    scheduled = datetime.fromisoformat(first_pitch) if first_pitch else None
    return CanonicalGame(
        game_id=_text(raw.get("game_id"), "game_id"),
        away=_normalize_team(team_name=away_name, rows=away_rows, phase=phase),
        home=_normalize_team(team_name=home_name, rows=home_rows, phase=phase),
        away_starter=_normalize_starter(
            raw.get("away_starter", starter_fallback.get("away_starter")),
            "away_starter",
        ),
        home_starter=_normalize_starter(
            raw.get("home_starter", starter_fallback.get("home_starter")),
            "home_starter",
        ),
        scheduled_first_pitch=scheduled,
        venue=raw.get("park", raw.get("venue")),
    )


def _slot_map(game: CanonicalGame) -> dict[str, tuple[str, int]]:
    return {
        player.player_id: (side.team_id, player.slot)
        for side in (game.away, game.home)
        for player in side.players
    }
