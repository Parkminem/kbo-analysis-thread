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
from analysis_tools.model_v2.sources import (
    RecordRecord,
    RelayEvent,
    ScheduleRecord,
)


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
class PlayByPlayEvidence:
    """Source-neutral play-by-play evidence with an explicit coverage bound."""

    events: tuple[PlayEventEvidence, ...]
    expected_event_count: int | None
    complete: bool

    def __post_init__(self) -> None:
        events = tuple(self.events)
        if any(type(event) is not PlayEventEvidence for event in events):
            raise PostgameNormalizationError(
                "play-by-play events must contain PlayEventEvidence values"
            )
        object.__setattr__(self, "events", events)
        if self.expected_event_count is not None and (
            type(self.expected_event_count) is not int
            or self.expected_event_count < 0
        ):
            raise PostgameNormalizationError(
                "play-by-play expected_event_count must be a nonnegative integer"
            )
        if type(self.complete) is not bool:
            raise PostgameNormalizationError("play-by-play complete must be boolean")
        if (
            self.expected_event_count is not None
            and len(events) > self.expected_event_count
        ):
            raise PostgameNormalizationError(
                "play-by-play event count cannot exceed expected_event_count"
            )


@dataclass(frozen=True)
class Task6PostgameSource:
    """Public adapter for cached Task 6 records, relay events, and snapshots.

    Construct this with normalized Task 6 values and pass ``None`` for both
    payload arguments to :func:`normalize_postgame`. The adapter never fills
    missing official box-score fields with defaults; final normalization raises
    an explicit unavailable-field error instead.
    """

    schedule: ScheduleRecord
    record: RecordRecord | None
    relay_events: tuple[RelayEvent, ...] | None
    snapshots: tuple[SourceSnapshot, ...]
    completed_at: datetime | None = None
    model_version: str = "kbo-v2.0.0"
    home_team_name: str | None = None
    away_team_name: str | None = None
    relay_expected_event_count: int | None = None
    relay_complete: bool = False

    def __post_init__(self) -> None:
        if type(self.schedule) is not ScheduleRecord:
            raise PostgameNormalizationError("Task6 adapter requires a ScheduleRecord")
        if self.record is not None and type(self.record) is not RecordRecord:
            raise PostgameNormalizationError("Task6 adapter requires a RecordRecord")
        if self.record is not None and self.record.game_id != self.schedule.game_id:
            raise PostgameNormalizationError("Task6 schedule and record game identity must match")
        if self.relay_events is not None:
            relay_events = tuple(self.relay_events)
            if any(type(event) is not RelayEvent for event in relay_events):
                raise PostgameNormalizationError("Task6 adapter requires RelayEvent values")
            object.__setattr__(self, "relay_events", relay_events)
        snapshots = tuple(self.snapshots)
        object.__setattr__(self, "snapshots", snapshots)
        if self.relay_expected_event_count is not None and (
            type(self.relay_expected_event_count) is not int
            or self.relay_expected_event_count < 0
        ):
            raise PostgameNormalizationError(
                "relay_expected_event_count must be a nonnegative integer"
            )
        if type(self.relay_complete) is not bool:
            raise PostgameNormalizationError("relay_complete must be boolean")

    def load_boxscore(self, payload: object) -> BoxscoreEvidence:
        del payload
        status, status_reason = _official_status(self.schedule.official_status)
        if status_reason is not None:
            return BoxscoreEvidence(
                model_version=self.model_version,
                schedule=self.schedule,
                record=self.record,
                completed_at=None,
                home_team_name=self.home_team_name,
                away_team_name=self.away_team_name,
                batting_lines=(),
                pitcher_lines=(),
            )
        if self.record is None:
            raise PostgameNormalizationError(
                "Task6 postgame unavailable fields: record"
            )
        missing = self._unavailable_boxscore_fields()
        if missing:
            raise PostgameNormalizationError(
                "Task6 postgame unavailable fields: " + ", ".join(sorted(missing))
            )
        batting_lines = tuple(self._batting_line(row) for row in self.record.team_batting)
        pitcher_lines = tuple(
            self._pitcher_line(row) for row in self.record.pitcher_appearances
        )
        return BoxscoreEvidence(
            model_version=self.model_version,
            schedule=self.schedule,
            record=self.record,
            completed_at=self.completed_at,
            home_team_name=self.home_team_name,
            away_team_name=self.away_team_name,
            batting_lines=batting_lines,
            pitcher_lines=pitcher_lines,
        )

    def load_play_by_play(
        self, payload: object, game: ScheduleRecord
    ) -> PlayByPlayEvidence | None:
        del payload
        if type(game) is not ScheduleRecord or game.game_id != self.schedule.game_id:
            raise PostgameNormalizationError("Task6 relay game identity does not match schedule")
        if self.relay_events is None:
            return None
        previous_state: dict[tuple[int, str], tuple[int | None, int | None]] = {}
        previous_score: dict[tuple[str, str], int | None] = {}
        events = []
        for relay in self.relay_events:
            if relay.game_id != game.game_id:
                raise PostgameNormalizationError("Task6 relay event game identity does not match schedule")
            team_id = relay.batting_team_id or ""
            key = (relay.inning, relay.half)
            score_team_id = game.away_team_id if relay.half == "top" else game.home_team_id
            score_key = (game.game_id, score_team_id)
            before_outs, before_mask = previous_state.get(key, (0, 0))
            after_mask = _relay_base_mask(relay.bases)
            score = relay.away_score if relay.half == "top" else relay.home_score
            if score_key in previous_score:
                prior_score = previous_score[score_key]
            else:
                # A zero baseline is proven only at the start of a game half
                # in inning one; later relay fragments may start mid-score.
                prior_score = 0 if relay.inning == 1 and score is not None else None
            runs = None if score is None or prior_score is None else score - prior_score
            if runs is not None and runs < 0:
                runs = None
            events.append(PlayEventEvidence(
                event_id=relay.source_event_id,
                batting_team_id=team_id,
                before_outs=before_outs,
                before_base_mask=before_mask,
                after_outs=relay.outs,
                after_base_mask=after_mask,
                runs_on_play=runs,
            ))
            previous_state[key] = (relay.outs, after_mask)
            previous_score[score_key] = score
        return PlayByPlayEvidence(
            tuple(events),
            expected_event_count=self.relay_expected_event_count,
            complete=self.relay_complete,
        )

    def source_snapshots(
        self, boxscore: object, play_by_play: object
    ) -> Sequence[SourceSnapshot]:
        del boxscore, play_by_play
        return self.snapshots

    def _relay_outcomes_by_team(self, outcome: str) -> dict[str, int] | None:
        terminal_events = self._terminal_relay_events()
        if terminal_events is None or any(
            event.batting_team_id is None for event in terminal_events
        ):
            return None
        teams = {event.batting_team_id for event in terminal_events}
        expected_teams = {self.schedule.away_team_id, self.schedule.home_team_id}
        if teams != expected_teams:
            return None
        counts = {
            team_id: 0
            for team_id in (self.schedule.away_team_id, self.schedule.home_team_id)
        }
        for event in terminal_events:
            if event.outcome == outcome:
                assert event.batting_team_id is not None
                counts[event.batting_team_id] = counts.get(event.batting_team_id, 0) + 1
        return counts

    def _pitcher_outcomes(self, player_id: str, outcome: str) -> int | None:
        terminal_events = self._terminal_relay_events()
        if terminal_events is None or any(
            event.pitcher_id is None for event in terminal_events
        ):
            return None
        return sum(
            event.outcome == outcome and event.pitcher_id == player_id
            for event in terminal_events
        )

    def _terminal_relay_events(self) -> tuple[RelayEvent, ...] | None:
        if self.relay_events is None:
            return None
        terminal_events = tuple(
            event for event in self.relay_events if event.outcome is not None
        )
        return terminal_events or None

    def _unavailable_boxscore_fields(self) -> set[str]:
        assert self.record is not None
        missing: set[str] = set()
        doubles = self._relay_outcomes_by_team("double")
        triples = self._relay_outcomes_by_team("triple")
        for row in self.record.team_batting:
            prefix = f"{row.team_id}.batting"
            declared = set(row.unavailable_fields) | set(self.record.unavailable_fields)
            if row.walks is None or "walks" in declared:
                missing.add(f"{prefix}.walks")
            if row.hit_by_pitch is None or "hit_by_pitch" in declared:
                missing.add(f"{prefix}.hit_by_pitch")
            if row.gdp is None or "gdp" in declared:
                missing.add(f"{prefix}.gdp")
            if row.lob is None or "lob" in declared:
                missing.add(f"{prefix}.lob")
            if not row.inning_runs or "inning_runs" in declared:
                missing.add(f"{prefix}.inning_runs")
            if doubles is None or row.team_id not in doubles:
                missing.add(f"{prefix}.doubles")
            if triples is None or row.team_id not in triples:
                missing.add(f"{prefix}.triples")
            for field in ("ibb", "sb", "cs", "errors", "at_bats"):
                if getattr(row, field, None) is None:
                    missing.add(f"{prefix}.{field}")
        for row in self.record.pitcher_appearances:
            prefix = f"{row.source_player_id}.pitcher"
            declared = set(row.unavailable_fields) | set(self.record.unavailable_fields)
            for field in (
                "batters_faced", "pitches", "hits", "walks", "hit_by_pitch",
                "home_runs", "strikeouts",
            ):
                if getattr(row, field) is None or field in declared:
                    missing.add(f"{prefix}.{field}")
            if self._pitcher_outcomes(row.source_player_id, "double") is None:
                missing.add(f"{prefix}.doubles")
            if self._pitcher_outcomes(row.source_player_id, "triple") is None:
                missing.add(f"{prefix}.triples")
            if not row.starter and not any(
                event.pitcher_id == row.source_player_id
                for event in self.relay_events or ()
            ):
                missing.add(f"{prefix}.entry_inning")
            if getattr(row, "inherited_runners", None) is None:
                missing.add(f"{prefix}.inherited_runners")
        return missing

    def _batting_line(self, row: object) -> TeamBattingLine:
        from analysis_tools.model_v2.sources import TeamBattingLine as Task6BattingLine
        assert isinstance(row, Task6BattingLine)
        doubles = self._relay_outcomes_by_team("double") or {}
        triples = self._relay_outcomes_by_team("triple") or {}
        return TeamBattingLine(
            ab=_required_task6_value(row, "at_bats"),
            h=row.hits,
            doubles=doubles[row.team_id],
            triples=triples[row.team_id],
            hr=row.home_runs,
            bb=row.walks,
            hbp=row.hit_by_pitch,
            ibb=_required_task6_value(row, "ibb"),
            sb=_required_task6_value(row, "sb"),
            cs=_required_task6_value(row, "cs"),
            gdp=row.gdp,
            runs=row.runs,
            team_id=row.team_id,
            lob=row.lob,
            errors=_required_task6_value(row, "errors"),
            inning_runs=row.inning_runs,
        )

    def _pitcher_line(self, row: object) -> PitcherEvidence:
        from analysis_tools.model_v2.sources import PitcherAppearance as Task6PitcherAppearance
        assert isinstance(row, Task6PitcherAppearance)
        doubles = self._pitcher_outcomes(row.source_player_id, "double")
        triples = self._pitcher_outcomes(row.source_player_id, "triple")
        if doubles is None or triples is None:
            raise PostgameNormalizationError(
                f"Task6 postgame unavailable fields: {row.source_player_id}.pitcher.hit_types"
            )
        entry_inning = min(
            (event.inning for event in self.relay_events or ()
             if event.pitcher_id == row.source_player_id),
            default=None,
        )
        if entry_inning is None:
            entry_inning = _required_task6_value(row, "entry_inning")
        return PitcherEvidence(
            team_id=row.team_id,
            player_id=row.source_player_id,
            player_name=row.player_name,
            starter=row.starter,
            outs=row.outs,
            batters_faced=row.batters_faced,
            pitches=row.pitches,
            hits=row.hits,
            doubles=doubles,
            triples=triples,
            home_runs=row.home_runs,
            walks=row.walks,
            hit_by_pitch=row.hit_by_pitch,
            strikeouts=row.strikeouts,
            runs=row.runs,
            role="STARTER" if row.starter else "RELIEF",
            entry_inning=entry_inning,
            inherited_runners=_required_task6_value(row, "inherited_runners"),
        )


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
    ) -> PlayByPlayEvidence | None:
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
    """Build an immutable artifact from official, already-cached evidence.

    A cached Task 6 feed uses ``Task6PostgameSource`` with ``None`` payload
    arguments; other source implementations may retain their own payload keys.
    """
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
    missing_home = [
        row for row in batting.values()
        if any(value is None for value in row.inning_runs)
    ]
    if any(
        value is None
        for row in batting.values()
        for value in row.inning_runs
        if row.team_id != evidence.schedule.home_team_id
    ):
        return "incomplete_inning_scores"
    if len(missing_home) > 1:
        return "incomplete_inning_scores"
    if missing_home:
        row = missing_home[0]
        last_inning = len(row.inning_runs)
        if sum(value is None for value in row.inning_runs) != 1:
            return "incomplete_inning_scores"
        known_home = sum(
            value for value in row.inning_runs if value is not None
        )
        away = batting[evidence.schedule.away_team_id]
        known_away = sum(value for value in away.inning_runs if value is not None)
        if not (
            row.team_id == evidence.schedule.home_team_id
            and row.inning_runs[-1] is None
            and last_inning >= 9
            and row.runs > away.runs
            and known_home == row.runs
            and known_away == away.runs
        ):
            return "incomplete_inning_scores"
    if any(
        sum(value for value in row.inning_runs if value is not None) != row.runs
        for row in batting.values()
    ):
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
    evidence: PlayByPlayEvidence | None,
    schedule: ScheduleRecord,
    reference: ReferenceStatistics,
) -> list[dict[str, object]] | None:
    if type(evidence) is not PlayByPlayEvidence:
        return None
    if (
        not evidence.complete
        or evidence.expected_event_count is None
        or len(evidence.events) != evidence.expected_event_count
    ):
        return None
    rows = evidence.events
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


def _relay_base_mask(
    bases: tuple[bool | None, bool | None, bool | None]
) -> int | None:
    if any(value is None for value in bases):
        return None
    return sum(1 << index for index, occupied in enumerate(bases) if occupied)


def _required_task6_value(row: object, field: str) -> int:
    value = row.get(field) if isinstance(row, dict) else getattr(row, field, None)
    if type(value) is not int or value < 0:
        raise PostgameNormalizationError(
            f"Task6 postgame unavailable fields: {field}"
        )
    return value


__all__ = [
    "BaseRunsTerms", "BoxscoreEvidence", "PitcherEvidence",
    "PlayByPlayEvidence", "PlayEventEvidence", "PostgameNormalizationError",
    "PostgameSource", "Task6PostgameSource",
    "TeamBattingLine", "calculate_baseruns", "calculate_baseruns_terms",
    "normalize_postgame",
]
