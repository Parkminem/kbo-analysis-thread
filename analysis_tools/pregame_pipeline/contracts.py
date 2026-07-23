from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class CanonicalPlayer:
    slot: int
    player_id: str
    name: str
    position: str
    bats: str | None = None


@dataclass(frozen=True)
class CanonicalStarter:
    player_id: str
    name: str
    hand: str


@dataclass(frozen=True)
class CanonicalTeamLineup:
    team_id: str
    team_name: str
    final_lineup: bool
    players: tuple[CanonicalPlayer, ...]


@dataclass(frozen=True)
class CanonicalGame:
    game_id: str
    away: CanonicalTeamLineup
    home: CanonicalTeamLineup
    away_starter: CanonicalStarter
    home_starter: CanonicalStarter
    scheduled_first_pitch: datetime | None
    venue: str | None


@dataclass(frozen=True)
class CanonicalSlate:
    game_date: date
    phase: str
    captured_at: datetime
    games: tuple[CanonicalGame, ...]


@dataclass(frozen=True)
class GameDelta:
    game_id: str
    added_player_ids: tuple[str, ...]
    removed_player_ids: tuple[str, ...]
    reordered_player_ids: tuple[str, ...]
    starter_changed: bool
    recompute_both_team_responses: bool


@dataclass(frozen=True)
class SlateDelta:
    games: dict[str, GameDelta]


@dataclass(frozen=True)
class SourceRecord:
    source_kind: str
    path: Path
    observed_at: datetime
    statistics_through: date | None
    content_hash: str
    freshness_status: str


@dataclass(frozen=True)
class PipelineIssue:
    stage: str
    reason: str
    retry: str
    quality_impact: str
    game_id: str | None = None
    player_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "game_id": self.game_id,
            "player_id": self.player_id,
            "reason": self.reason,
            "retry": self.retry,
            "quality_impact": self.quality_impact,
        }


class SourceDiscoveryResult(tuple):
    def __new__(cls, records, issues):
        result = super().__new__(cls, tuple(records))
        object.__setattr__(result, "_issues", tuple(issues))
        return result

    def __setattr__(self, name, value):
        raise AttributeError(f"{type(self).__name__} is immutable")

    @property
    def records(self):
        return tuple(self)

    @property
    def issues(self):
        return self._issues
