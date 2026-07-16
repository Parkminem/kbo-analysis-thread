"""Normalize official postgame evidence and calculate expected runs."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import math
from typing import Protocol, Sequence, runtime_checkable

from analysis_tools.model_v2.reference_stats import (
    ReferenceStatistics,
    ReferenceStatsError,
    _validate_artifact as _validate_reference_artifact,
)
from analysis_tools.model_v2.schemas import PostgameArtifact, SourceSnapshot
from analysis_tools.model_v2.sources import RecordRecord, ScheduleRecord


KST_OFFSET = timedelta(hours=9)
_NONFATAL_REASONS = ("re24_incomplete",)


class PostgameNormalizationError(ValueError):
    """Official postgame evidence is malformed or incoherent."""


@dataclass(frozen=True)
class TeamBattingLine:
    """Complete official batting line used by the fixed BaseRuns formula."""

    ab: int
    h: int
    doubles: int
    triples: int
    hr: int
    bb: int
    hbp: int
    ibb: int
    sb: int
    cs: int
    gdp: int
    runs: int
    team_id: str | None = None
    lob: int | None = None
    errors: int | None = None
    inning_runs: tuple[int | None, ...] = ()

    def __post_init__(self) -> None:
        if self.team_id is not None and (
            type(self.team_id) is not str or not self.team_id.strip()
        ):
            raise PostgameNormalizationError("team_id must be nonblank when present")
        fields = (
            "ab", "h", "doubles", "triples", "hr", "bb", "hbp", "ibb",
            "sb", "cs", "gdp", "runs",
        )
        if any(type(getattr(self, name)) is not int or getattr(self, name) < 0 for name in fields):
            raise PostgameNormalizationError("batting counts must be nonnegative integers")
        if self.h > self.ab:
            raise PostgameNormalizationError("hits cannot exceed at bats")
        if self.doubles + self.triples + self.hr > self.h:
            raise PostgameNormalizationError("extra-base hits cannot exceed hits")
        if self.ibb > self.bb:
            raise PostgameNormalizationError("intentional walks cannot exceed walks")
        if any(
            value is not None and (type(value) is not int or value < 0)
            for value in (self.lob, self.errors)
        ):
            raise PostgameNormalizationError("optional batting counts must be nonnegative integers")
        if not isinstance(self.inning_runs, (tuple, list)):
            raise PostgameNormalizationError("inning_runs must be an ordered collection")
        innings = tuple(self.inning_runs)
        if any(value is not None and (type(value) is not int or value < 0) for value in innings):
            raise PostgameNormalizationError("inning runs must be nonnegative integers or None")
        object.__setattr__(self, "inning_runs", innings)


@dataclass(frozen=True)
class PitcherEvidence:
    """Official appearance details supplementing the Task 6 record row."""

    team_id: str
    player_id: str
    player_name: str
    starter: bool
    outs: int
    batters_faced: int
    pitches: int
    hits: int
    doubles: int
    triples: int
    home_runs: int
    walks: int
    hit_by_pitch: int
    strikeouts: int
    runs: int
    role: str
    entry_inning: int
    inherited_runners: int

    def __post_init__(self) -> None:
        if any(type(value) is not str or not value.strip() for value in (
            self.team_id, self.player_id, self.player_name, self.role,
        )):
            raise PostgameNormalizationError("pitcher identities and role must be nonblank")
        if type(self.starter) is not bool:
            raise PostgameNormalizationError("pitcher starter must be boolean")
        counts = (
            self.outs, self.batters_faced, self.pitches, self.hits, self.doubles,
            self.triples, self.home_runs, self.walks, self.hit_by_pitch,
            self.strikeouts, self.runs, self.inherited_runners,
        )
        if any(type(value) is not int or value < 0 for value in counts):
            raise PostgameNormalizationError("pitcher counts must be nonnegative integers")
        if type(self.entry_inning) is not int or not 1 <= self.entry_inning <= 30:
            raise PostgameNormalizationError("pitcher entry inning is invalid")
        if self.doubles + self.triples + self.home_runs > self.hits:
            raise PostgameNormalizationError("pitcher extra-base hits cannot exceed hits")


@dataclass(frozen=True)
class BoxscoreEvidence:
    """Source-neutral box score built around Task 6 schedule/record adapters."""

    model_version: str
    schedule: ScheduleRecord
    record: RecordRecord | None
    completed_at: datetime | None
    home_team_name: str | None
    away_team_name: str | None
    batting_lines: tuple[TeamBattingLine, ...]
    pitcher_lines: tuple[PitcherEvidence, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "batting_lines", tuple(self.batting_lines))
        object.__setattr__(self, "pitcher_lines", tuple(self.pitcher_lines))


@dataclass(frozen=True)
class PlayEventEvidence:
    """A scoring event with explicit before and after run-expectancy states."""

    event_id: str
    batting_team_id: str
    before_outs: int | None = None
    before_base_mask: int | None = None
    after_outs: int | None = None
    after_base_mask: int | None = None
    runs_on_play: int | None = None


@dataclass(frozen=True)
class BaseRunsTerms:
    total_bases: int
    a: float
    b: float
    c: float
    d: float
    denominator: float
    raw_value: float
    value: float
    handling: str


@runtime_checkable
class PostgameSource(Protocol):
    """Adapter boundary for cached schedule, record, relay, and provenance data."""

    def load_boxscore(self, payload: object) -> BoxscoreEvidence:
        ...

    def load_play_by_play(
        self, payload: object, game: ScheduleRecord
    ) -> Sequence[PlayEventEvidence] | None:
        ...

    def source_snapshots(
        self, boxscore: object, play_by_play: object
    ) -> Sequence[SourceSnapshot]:
        ...


def calculate_baseruns_terms(stats: TeamBattingLine) -> BaseRunsTerms:
    """Return every term in the frozen BaseRuns formula.

    A zero denominator contributes zero interaction runs. A mathematically
    negative raw estimate is retained in ``raw_value`` but clamped to zero in
    ``value`` because the artifact schema forbids negative expected runs.
    """
    if type(stats) is not TeamBattingLine:
        raise TypeError("stats must be a TeamBattingLine")
    total_bases = stats.h + stats.doubles + 2 * stats.triples + 3 * stats.hr
    a = float(stats.h + stats.bb + stats.hbp - stats.hr)
    b = 1.4 * total_bases - 0.6 * stats.h - 3 * stats.hr + 0.1 * (
        stats.bb + stats.hbp - stats.ibb
    )
    c = float(stats.ab - stats.h + stats.cs + stats.gdp)
    d = float(stats.hr)
    raw, value, handling = _resolve_baseruns(a, b, c, d)
    return BaseRunsTerms(total_bases, a, b, c, d, b + c, raw, value, handling)


def calculate_baseruns(stats: TeamBattingLine) -> float:
    return calculate_baseruns_terms(stats).value


def _resolve_baseruns(
    a: float, b: float, c: float, d: float
) -> tuple[float, float, str]:
    denominator = b + c
    if denominator == 0:
        raw = d
        return raw, max(raw, 0.0), "zero_denominator"
    raw = a * b / denominator + d
    if not math.isfinite(raw):
        raise PostgameNormalizationError("BaseRuns formula produced a non-finite value")
    if raw < 0:
        return raw, 0.0, "clamped_negative"
    return raw, raw, "formula"


def normalize_postgame(
    boxscore: object,
    play_by_play: object,
    source: PostgameSource,
    reference_stats: ReferenceStatistics,
) -> PostgameArtifact:
    """Build an immutable artifact from official, already-cached evidence."""
    if not isinstance(source, PostgameSource):
        raise TypeError("source must implement PostgameSource")
    reference = _validated_reference(reference_stats)
    snapshots = _validated_snapshots(source.source_snapshots(boxscore, play_by_play))
    evidence = source.load_boxscore(boxscore)
    if type(evidence) is not BoxscoreEvidence:
        raise PostgameNormalizationError("source returned invalid boxscore evidence")
    status, status_reason = _official_status(evidence.schedule.official_status)
    _validate_boxscore_identity(evidence, require_completed=status_reason is None)
    if status_reason is None:
        assert evidence.completed_at is not None
        if any(row.captured_at < evidence.completed_at for row in snapshots):
            raise PostgameNormalizationError(
                "official FINAL source snapshots cannot predate completed_at"
            )
    common = {
        "schema_version": "2.0",
        "model_version": evidence.model_version,
        "game_id": evidence.schedule.game_id,
        "home_team": {"team_id": evidence.schedule.home_team_id, "name": evidence.home_team_name},
        "away_team": {"team_id": evidence.schedule.away_team_id, "name": evidence.away_team_name},
        "official_status": status,
        "source_snapshots": snapshots,
        "reference_stats_revision": reference.content_hash,
    }
    if status_reason is not None:
        return PostgameArtifact.model_validate({**common, "exclusion_reasons": [status_reason]})
    incomplete_reason = _incomplete_final_reason(evidence)
    if incomplete_reason is not None:
        return PostgameArtifact.model_validate({**common, "exclusion_reasons": [incomplete_reason]})
    payload = _completed_payload(evidence)
    events = source.load_play_by_play(play_by_play, evidence.schedule)
    re24 = _calculate_re24(events, evidence.schedule, reference)
    reasons: tuple[str, ...] = () if re24 is not None else _NONFATAL_REASONS
    return PostgameArtifact.model_validate({
        **common, **payload, "re24": re24, "exclusion_reasons": reasons,
    })


def _validated_reference(reference: ReferenceStatistics) -> ReferenceStatistics:
    if type(reference) is not ReferenceStatistics:
        raise TypeError("reference_stats must be an immutable ReferenceStatistics artifact")
    try:
        _validate_reference_artifact(reference)
    except (ReferenceStatsError, ValueError) as error:
        raise PostgameNormalizationError(f"invalid reference statistics: {error}") from error
    return reference


def _validated_snapshots(rows: Sequence[SourceSnapshot]) -> tuple[SourceSnapshot, ...]:
    try:
        snapshots = tuple(
            row if type(row) is SourceSnapshot else SourceSnapshot.model_validate(row)
            for row in rows
        )
    except (TypeError, ValueError) as error:
        raise PostgameNormalizationError(f"invalid source snapshot: {error}") from error
    if not snapshots or any(
        row.sha256 is None or row.source_url is None or row.captured_at is None
        for row in snapshots
    ):
        raise PostgameNormalizationError("official audit payloads require hashed source snapshots with a URL")
    return snapshots


def _validate_boxscore_identity(
    evidence: BoxscoreEvidence, *, require_completed: bool
) -> None:
    schedule = evidence.schedule
    record = evidence.record
    if type(schedule) is not ScheduleRecord:
        raise PostgameNormalizationError("boxscore must contain a Task 6 schedule row")
    teams = {schedule.home_team_id, schedule.away_team_id}
    if len(teams) != 2:
        raise PostgameNormalizationError("home and away identities must differ")
    _require_kst(schedule.first_pitch, "scheduled first pitch")
    if record is not None:
        if type(record) is not RecordRecord or record.game_id != schedule.game_id:
            raise PostgameNormalizationError("schedule and record game identity must match")
        if require_completed and (
            {row.team_id for row in record.team_batting} != teams
            or {row.team_id for row in record.pitcher_appearances} != teams
        ):
            raise PostgameNormalizationError("record team identity does not match schedule")
    elif require_completed:
        raise PostgameNormalizationError("official FINAL requires a Task 6 record row")
    if evidence.completed_at is not None:
        _require_kst(evidence.completed_at, "completed_at")
        if evidence.completed_at < schedule.first_pitch:
            raise PostgameNormalizationError("completed_at cannot precede first pitch")
    elif require_completed:
        raise PostgameNormalizationError("official FINAL requires completed_at")


def _require_kst(value: datetime, label: str) -> None:
    if type(value) is not datetime or value.tzinfo is None or value.utcoffset() != KST_OFFSET:
        raise PostgameNormalizationError(f"{label} must be timezone-aware KST")


def _official_status(value: str) -> tuple[str, str | None]:
    if type(value) is not str:
        return "SUSPENDED", "not_official_final"
    status = value.strip().lower().replace("-", "_").replace(" ", "_")
    if status == "final":
        return "FINAL", None
    if status in {"cancelled", "canceled"}:
        return "CANCELLED", "cancelled"
    if status in {"no_game", "no_contest"}:
        return "NO_CONTEST", "no_game"
    if status == "suspended":
        return "SUSPENDED", "unfinished_suspension"
    if status in {"postponed", "postponed_game"}:
        return "POSTPONED", "postponed"
    return "SUSPENDED", "not_official_final"


def _incomplete_final_reason(evidence: BoxscoreEvidence) -> str | None:
    if evidence.record is None:
        return "missing_official_record"
    if evidence.record.completion_status != "final":
        return "record_not_official_final"
    teams = {evidence.schedule.home_team_id, evidence.schedule.away_team_id}
    batting = {row.team_id: row for row in evidence.batting_lines}
    if set(batting) != teams or len(evidence.batting_lines) != 2:
        return "incomplete_team_batting"
    if any(row.lob is None or row.errors is None for row in batting.values()):
        return "incomplete_team_batting"
    lengths = {len(row.inning_runs) for row in batting.values()}
    if len(lengths) != 1 or next(iter(lengths)) < 5:
        return "incomplete_inning_scores"
    if any(value is None for row in batting.values() for value in row.inning_runs):
        return "incomplete_inning_scores"
    if any(sum(row.inning_runs) != row.runs for row in batting.values()):
        return "incoherent_inning_scores"
    source_batting = {row.team_id: row for row in evidence.record.team_batting}
    for team, row in batting.items():
        source_row = source_batting.get(team)
        if source_row is None or (
            source_row.runs != row.runs
            or source_row.hits != row.h
            or source_row.home_runs != row.hr
            or (source_row.walks is not None and source_row.walks != row.bb)
            or (source_row.hit_by_pitch is not None and source_row.hit_by_pitch != row.hbp)
            or (
                source_row.extra_base_hits is not None
                and source_row.extra_base_hits != row.doubles + row.triples + row.hr
            )
            or (source_row.gdp is not None and source_row.gdp != row.gdp)
            or (source_row.lob is not None and source_row.lob != row.lob)
            or (source_row.inning_runs and source_row.inning_runs != row.inning_runs)
        ):
            return "incoherent_team_batting"
    pitchers = {row.player_id: row for row in evidence.pitcher_lines}
    appearances = {row.source_player_id: row for row in evidence.record.pitcher_appearances}
    if set(pitchers) != set(appearances) or not pitchers:
        return "incomplete_pitcher_lines"
    if any(pitchers[player_id].team_id != row.team_id for player_id, row in appearances.items()):
        return "incoherent_pitcher_identity"
    for player_id, source_row in appearances.items():
        row = pitchers[player_id]
        optional_pairs = (
            (source_row.batters_faced, row.batters_faced),
            (source_row.pitches, row.pitches),
            (source_row.hits, row.hits),
            (source_row.walks, row.walks),
            (source_row.hit_by_pitch, row.hit_by_pitch),
            (source_row.home_runs, row.home_runs),
            (source_row.strikeouts, row.strikeouts),
        )
        if (
            source_row.starter != row.starter
            or source_row.outs != row.outs
            or source_row.runs != row.runs
            or any(left is not None and left != right for left, right in optional_pairs)
        ):
            return "incoherent_pitcher_lines"
    if any(
        sum(row.starter for row in evidence.pitcher_lines if row.team_id == team) != 1
        for team in teams
    ):
        return "incomplete_starter_lines"
    return None


def _completed_payload(evidence: BoxscoreEvidence) -> dict[str, object]:
    schedule = evidence.schedule
    batting = {row.team_id: row for row in evidence.batting_lines}
    home = batting[schedule.home_team_id]
    away = batting[schedule.away_team_id]
    inning_scores = [
        {"inning": inning, "home": home_run, "away": away_run}
        for inning, (home_run, away_run) in enumerate(
            zip(home.inning_runs, away.inning_runs, strict=True), start=1
        )
    ]
    starter_lines = []
    reliever_lines = []
    for row in evidence.pitcher_lines:
        if row.starter:
            starter_lines.append({
                "player_id": row.player_id, "team_id": row.team_id,
                "outs": row.outs, "batters_faced": row.batters_faced,
                "pitches": row.pitches, "hits": row.hits,
                "doubles": row.doubles, "triples": row.triples,
                "home_runs": row.home_runs, "walks": row.walks,
                "hit_by_pitch": row.hit_by_pitch, "strikeouts": row.strikeouts,
                "runs": row.runs,
            })
        else:
            reliever_lines.append({
                "player_id": row.player_id, "team_id": row.team_id,
                "role": row.role, "entry_inning": row.entry_inning,
                "outs": row.outs, "pitches": row.pitches,
                "inherited_runners": row.inherited_runners, "runs": row.runs,
            })
    team_lines = [{
        "team_id": row.team_id, "hits": row.h, "walks": row.bb,
        "hit_by_pitch": row.hbp,
        "extra_base_hits": row.doubles + row.triples + row.hr,
        "home_runs": row.hr, "grounded_into_double_plays": row.gdp,
        "left_on_base": row.lob, "stolen_bases": row.sb,
        "caught_stealing": row.cs, "errors": row.errors, "runs": row.runs,
    } for row in evidence.batting_lines]
    return {
        "completed_at": evidence.completed_at,
        "final_score": {"home": home.runs, "away": away.runs},
        "first_five_score": {"home": sum(home.inning_runs[:5]), "away": sum(away.inning_runs[:5])},
        "inning_scores": inning_scores,
        "starter_lines": starter_lines,
        "reliever_lines": reliever_lines,
        "team_lines": team_lines,
        "base_runs": [
            {"team_id": row.team_id, "value": calculate_baseruns(row)}
            for row in evidence.batting_lines
        ],
    }


def _calculate_re24(
    events: Sequence[PlayEventEvidence] | None,
    schedule: ScheduleRecord,
    reference: ReferenceStatistics,
) -> list[dict[str, object]] | None:
    if events is None:
        return None
    rows = tuple(events)
    teams = {schedule.home_team_id, schedule.away_team_id}
    if not rows or any(type(row) is not PlayEventEvidence for row in rows):
        return None
    required = ("before_outs", "before_base_mask", "after_outs", "after_base_mask", "runs_on_play")
    if any(any(getattr(row, field) is None for field in required) for row in rows):
        return None
    if any(row.batting_team_id not in teams for row in rows):
        raise PostgameNormalizationError("play-by-play team identity does not match schedule")
    table = {(row.outs, row.base_mask): row.expected_runs for row in reference.run_expectancy}
    values = {team: 0.0 for team in teams}
    for row in rows:
        assert row.before_outs is not None and row.before_base_mask is not None
        assert row.after_outs is not None and row.after_base_mask is not None
        assert row.runs_on_play is not None
        if (
            type(row.before_outs) is not int or not 0 <= row.before_outs <= 2
            or type(row.after_outs) is not int or not 0 <= row.after_outs <= 3
            or type(row.before_base_mask) is not int or not 0 <= row.before_base_mask <= 7
            or type(row.after_base_mask) is not int or not 0 <= row.after_base_mask <= 7
            or type(row.runs_on_play) is not int or row.runs_on_play < 0
        ):
            return None
        before = table[(row.before_outs, row.before_base_mask)]
        after = 0.0 if row.after_outs == 3 else table[(row.after_outs, row.after_base_mask)]
        values[row.batting_team_id] += row.runs_on_play + after - before
    return [
        {"team_id": team, "value": values[team]}
        for team in (schedule.away_team_id, schedule.home_team_id)
    ]


__all__ = [
    "BaseRunsTerms", "BoxscoreEvidence", "PitcherEvidence",
    "PlayEventEvidence", "PostgameNormalizationError", "PostgameSource",
    "TeamBattingLine", "calculate_baseruns", "calculate_baseruns_terms",
    "normalize_postgame",
]
