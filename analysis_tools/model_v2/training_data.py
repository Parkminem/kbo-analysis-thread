"""Canonical immutable training units for KBO model V2."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, fields, is_dataclass
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import tempfile
from types import MappingProxyType
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

from analysis_tools.model_v2.sources import (
    OfficialBatterHit,
    OfficialBatterTotals,
    ScheduleRecord,
    SourceCacheError,
    SourceSnapshotCache,
    SourceValidationError,
    canonical_json_hash,
    normalize_record_batter_hits,
    normalize_record_batter_totals,
)


KST = timezone(timedelta(hours=9))
SCHEMA_VERSION = "2.0"
ID_MAPPING_CONTRACT = "naver-source-player-v1"
MAX_HISTORY_BYTES = 32 * 1024 * 1024
MAX_LINE_BYTES = 2 * 1024 * 1024
MAX_GAMES = 10_000
MAX_ROWS = 250_000
CACHE_LABEL_AVAILABILITY_POLICY = "last-observed-pitch-or-first-pitch-plus-24h-v1"
_SHA256 = re.compile(r"^sha256:[0-9a-f]{64}$")
_COMMIT = re.compile(r"^[0-9a-f]{40}$")
_GAME_ID = re.compile(r"^\d{8}-[A-Z0-9]+-[A-Z0-9]+(?:-G[12])?$")
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_MARKET_TERMS = ("market", "odds", "price", "payout", "line_movement", "line-movement")
_HITS = frozenset({"single", "double", "triple", "home_run"})
_OPPORTUNITIES = _HITS | frozenset({"out", "field_out", "strikeout", "error", "fielders_choice"})
_AT_BAT_OUTCOMES = _OPPORTUNITIES | frozenset({"double_play"})


class TrainingDataError(ValueError):
    """Normalized evidence or a canonical training artifact is invalid."""


class _OfficialTerminalMismatch(TrainingDataError):
    pass


@dataclass(frozen=True)
class RunExpectancyObservation:
    outs: int
    base_mask: int
    runs_to_end: int
    source_hashes: tuple[str, ...]


@dataclass(frozen=True)
class NormalizedTeamSegment:
    team_id: str
    segment_id: str
    hits: int
    walks: int
    hit_by_pitch: int
    extra_base_hits: int
    home_runs: int
    gdp: int
    lob: int
    runs: int
    re_observations: tuple[RunExpectancyObservation, ...] = ()

    @property
    def traffic(self) -> int:
        return self.hits + self.walks + self.hit_by_pitch


@dataclass(frozen=True)
class NormalizedPitcher:
    team_id: str
    source_player_id: str
    player_name: str
    starter: bool
    outs: int
    batters_faced: int
    pitches: int
    hits: int
    walks: int
    hit_by_pitch: int
    home_runs: int
    strikeouts: int
    runs: int
    entry_inning: int | None
    inherited_runners: int | None
    role: str
    tier_evidence: tuple[str, ...]
    leverage_band: str

    @property
    def walks_hbp(self) -> int:
        return self.walks + self.hit_by_pitch


@dataclass(frozen=True)
class NormalizedBullpen:
    team_id: str
    outs: int
    runs: int
    role_mixture: tuple[tuple[str, int], ...]
    leverage_band: str


@dataclass(frozen=True)
class NormalizedPitchEvent:
    game_id: str
    source_event_id: str
    event_at: datetime | None
    batting_team_id: str
    batter_id: str
    pitcher_id: str
    pitch_type: str | None
    velocity_band: str | None
    result: str
    source_hashes: tuple[str, ...]

    def canonical_data(self) -> dict[str, Any]:
        return _jsonable(self)


@dataclass(frozen=True)
class NormalizedHistoricalGame:
    schema_version: str
    game_id: str
    source_game_id: str
    game_date: date
    scheduled_first_pitch: datetime
    label_available_at: datetime
    season_type: str
    completion_status: str
    away_team_id: str
    home_team_id: str
    source_hashes: tuple[str, ...]
    team_segments: tuple[NormalizedTeamSegment, ...]
    pitchers: tuple[NormalizedPitcher, ...]
    bullpens: tuple[NormalizedBullpen, ...]
    pitch_events: tuple[NormalizedPitchEvent, ...]

    @property
    def regular_season(self) -> bool:
        return self.season_type == "regular"


@dataclass(frozen=True)
class FeatureEvidence:
    game_id: str
    label_available_at: datetime
    source_hashes: tuple[str, ...]


@dataclass(frozen=True)
class ResponseFeature:
    label: str
    opportunities: int
    avg: float


@dataclass(frozen=True)
class StarterFeatures:
    prior_appearances: int
    prior_outs: int
    prior_batters_faced: int
    prior_hits: int
    prior_walks_hbp: int
    prior_home_runs: int
    prior_strikeouts: int
    prior_runs: int
    prior_evidence: tuple[FeatureEvidence, ...]


@dataclass(frozen=True)
class TeamGameFeatures:
    prior_games: int
    prior_traffic: int
    prior_runs: int
    prior_evidence: tuple[FeatureEvidence, ...]
    pitch_responses: tuple[ResponseFeature, ...]
    velocity_responses: tuple[ResponseFeature, ...]
    pitch_response_quality: str
    pitch_response_unavailable_reason: str | None
    pitch_response_source_hashes: tuple[str, ...]
    pitch_response_event_hashes: tuple[str, ...]
    pitch_response_event_count: int


@dataclass(frozen=True)
class RelieverFeatures:
    prior_appearances: int
    prior_outs: int
    prior_runs: int
    prior_inherited_runners: int
    prior_evidence: tuple[FeatureEvidence, ...]


@dataclass(frozen=True)
class BullpenFeatures:
    prior_segments: int
    prior_outs: int
    prior_runs: int
    prior_evidence: tuple[FeatureEvidence, ...]


@dataclass(frozen=True)
class StarterLabels:
    outs: int
    batters_faced: int
    hits: int
    walks: int
    hit_by_pitch: int
    walks_hbp: int
    home_runs: int
    strikeouts: int
    runs: int
    exit_before_4: bool
    exit_before_5: bool
    exit_before_6: bool


@dataclass(frozen=True)
class TeamGameLabels:
    traffic: int
    hits: int
    walks: int
    hit_by_pitch: int
    extra_base_hits: int
    home_runs: int
    gdp: int
    lob: int
    runs: int
    re_observations: tuple[RunExpectancyObservation, ...]


@dataclass(frozen=True)
class RelieverLabels:
    role: str
    tier_evidence: tuple[str, ...]
    entry_inning: int
    pitches: int
    inherited_runners: int
    runs: int


@dataclass(frozen=True)
class BullpenLabels:
    outs: int
    innings: float
    role_mixture: tuple[tuple[str, int], ...]
    runs: int
    leverage_band: str


_FEATURE_SCHEMA = {
    "schema_version": SCHEMA_VERSION,
    "starter": [field.name for field in fields(StarterFeatures)],
    "team_game": [field.name for field in fields(TeamGameFeatures)],
    "reliever": [field.name for field in fields(RelieverFeatures)],
    "bullpen": [field.name for field in fields(BullpenFeatures)],
}
FEATURE_SCHEMA_HASH = canonical_json_hash(_FEATURE_SCHEMA)


@dataclass(frozen=True)
class StarterAppearanceRow:
    schema_version: str
    row_family: str
    natural_key: str
    game_id: str
    team_id: str
    player_id: str
    source_player_id: str
    segment_id: str
    id_mapping_contract: str
    game_date: date
    scheduled_first_pitch: datetime
    feature_as_of: datetime
    label_available_at: datetime
    source_hashes: tuple[str, ...]
    feature_schema_hash: str
    regular_season: bool
    completion_status: str
    features: StarterFeatures
    labels: StarterLabels


@dataclass(frozen=True)
class TeamGameSegmentRow:
    schema_version: str
    row_family: str
    natural_key: str
    game_id: str
    team_id: str
    player_id: None
    source_player_id: None
    segment_id: str
    id_mapping_contract: str
    game_date: date
    scheduled_first_pitch: datetime
    feature_as_of: datetime
    label_available_at: datetime
    source_hashes: tuple[str, ...]
    feature_schema_hash: str
    regular_season: bool
    completion_status: str
    features: TeamGameFeatures
    labels: TeamGameLabels


@dataclass(frozen=True)
class RelieverAppearanceRow:
    schema_version: str
    row_family: str
    natural_key: str
    game_id: str
    team_id: str
    player_id: str
    source_player_id: str
    segment_id: str
    id_mapping_contract: str
    game_date: date
    scheduled_first_pitch: datetime
    feature_as_of: datetime
    label_available_at: datetime
    source_hashes: tuple[str, ...]
    feature_schema_hash: str
    regular_season: bool
    completion_status: str
    features: RelieverFeatures
    labels: RelieverLabels


@dataclass(frozen=True)
class BullpenSegmentRow:
    schema_version: str
    row_family: str
    natural_key: str
    game_id: str
    team_id: str
    player_id: None
    source_player_id: None
    segment_id: str
    id_mapping_contract: str
    game_date: date
    scheduled_first_pitch: datetime
    feature_as_of: datetime
    label_available_at: datetime
    source_hashes: tuple[str, ...]
    feature_schema_hash: str
    regular_season: bool
    completion_status: str
    features: BullpenFeatures
    labels: BullpenLabels


TrainingRow = StarterAppearanceRow | TeamGameSegmentRow | RelieverAppearanceRow | BullpenSegmentRow


@dataclass(frozen=True)
class TrainingDataset:
    starter_appearances: tuple[StarterAppearanceRow, ...]
    team_game_segments: tuple[TeamGameSegmentRow, ...]
    reliever_appearances: tuple[RelieverAppearanceRow, ...]
    bullpen_segments: tuple[BullpenSegmentRow, ...]
    training_hash: str
    excluded_reasons: tuple[tuple[str, int], ...] = ()
    builder_commit: str | None = None

    @property
    def all_rows(self) -> tuple[TrainingRow, ...]:
        return (*self.starter_appearances, *self.team_game_segments, *self.reliever_appearances, *self.bullpen_segments)

    @property
    def row_counts(self) -> dict[str, int]:
        return {
            "starter-appearance": len(self.starter_appearances),
            "team-game-segment": len(self.team_game_segments),
            "reliever-appearance": len(self.reliever_appearances),
            "bullpen-segment": len(self.bullpen_segments),
        }

    def select_through_season(self, season: int) -> TrainingDataset:
        selected = _dataset_from_rows(row for row in self.all_rows if row.game_date.year <= season)
        return TrainingDataset(
            selected.starter_appearances, selected.team_game_segments,
            selected.reliever_appearances, selected.bullpen_segments,
            selected.training_hash, (), self.builder_commit,
        )

    def with_rows(self, rows: Iterable[TrainingRow]) -> TrainingDataset:
        selected = _dataset_from_rows(rows, validate=False)
        return TrainingDataset(
            selected.starter_appearances, selected.team_game_segments,
            selected.reliever_appearances, selected.bullpen_segments,
            selected.training_hash, self.excluded_reasons, self.builder_commit,
        )


@dataclass(frozen=True)
class TrainingPublication:
    manifest_path: Path
    training_hash: str
    file_hashes: tuple[tuple[str, str], ...]


_HISTORY_FIELDS = {
    "schema_version", "game_id", "source_game_id", "game_date", "scheduled_first_pitch",
    "label_available_at", "season_type", "completion_status", "away_team_id", "home_team_id",
    "source_hashes", "team_segments", "pitchers", "bullpens", "pitch_events",
}


def load_normalized_history(path: str | os.PathLike[str]) -> tuple[NormalizedHistoricalGame, ...]:
    source = Path(path)
    _require_regular_file(source, "normalized history")
    if source.stat().st_size > MAX_HISTORY_BYTES:
        raise TrainingDataError("normalized history exceeds size limit")
    games: list[NormalizedHistoricalGame] = []
    seen: set[str] = set()
    with source.open("rb") as handle:
        for number, line in enumerate(handle, 1):
            if len(line) > MAX_LINE_BYTES:
                raise TrainingDataError(f"normalized history line {number} exceeds size limit")
            if not line.strip():
                continue
            if len(games) >= MAX_GAMES:
                raise TrainingDataError("normalized history exceeds game limit")
            try:
                raw = json.loads(line.decode("utf-8"), object_pairs_hook=_unique_object)
            except (UnicodeDecodeError, json.JSONDecodeError, TrainingDataError) as error:
                raise TrainingDataError(f"invalid normalized history line {number}: {error}") from error
            game = parse_normalized_game(raw)
            if game.game_id in seen:
                raise TrainingDataError(f"duplicate normalized game ID: {game.game_id}")
            games.append(game)
            seen.add(game.game_id)
    if not games:
        raise TrainingDataError("normalized history is empty")
    return tuple(games)


def load_normalized_source_cache(
    root: str | os.PathLike[str],
    *,
    start: date,
    end: date,
    regular_season_only: bool = False,
) -> tuple[NormalizedHistoricalGame, ...]:
    """Load only verified normalized Task 6 envelopes from a source cache."""
    directory = Path(root)
    _require_directory(directory, "source cache")
    if type(start) is not date or type(end) is not date or start > end:
        raise TrainingDataError("source cache date range is invalid")
    cache = SourceSnapshotCache(directory)
    games: list[NormalizedHistoricalGame] = []
    current = start
    while current <= end:
        if not cache.exists("naver", current, "_daily", "schedule"):
            raise TrainingDataError(f"source cache is missing schedule envelope for {current.isoformat()}")
        try:
            schedule_envelope = cache.read("naver", current, "_daily", "schedule")
        except SourceCacheError as error:
            raise TrainingDataError(str(error)) from error
        if schedule_envelope.normalized_hash is None:
            raise TrainingDataError(f"schedule envelope lacks verified normalization for {current.isoformat()}")
        for schedule in schedule_envelope.normalized:
            if not isinstance(schedule, Mapping):
                raise TrainingDataError("normalized schedule row must be an object")
            if schedule.get("official_status") != "final":
                continue
            game = _game_from_verified_cache(cache, schedule_envelope, schedule, regular_season_only=regular_season_only)
            if game is not None:
                games.append(game)
        current += timedelta(days=1)
    if not games:
        raise TrainingDataError("source cache contains no completed games in range")
    return tuple(games)


def _game_from_verified_cache(
    cache: SourceSnapshotCache,
    schedule_envelope: Any,
    schedule: Mapping[str, Any],
    *,
    regular_season_only: bool,
) -> NormalizedHistoricalGame | None:
    game_id = _game_id(schedule.get("game_id"))
    game_date = _date(str(schedule.get("game_date")), "game_date")
    source_game_id = _safe_id(schedule.get("source_game_id"), "source_game_id")
    first_pitch = _timestamp(str(schedule.get("first_pitch")), "scheduled_first_pitch")
    away = _team_id(schedule.get("away_team_id"))
    home = _team_id(schedule.get("home_team_id"))
    try:
        record_envelope = cache.read("naver", game_date, game_id, "record")
    except SourceCacheError as error:
        raise TrainingDataError(f"{game_id}: {error}") from error
    if record_envelope.normalized_hash is None:
        raise TrainingDataError(f"{game_id}: record envelope lacks verified normalization")
    if len(record_envelope.normalized) != 1 or not isinstance(record_envelope.normalized[0], Mapping):
        raise TrainingDataError(f"{game_id}: normalized record envelope is invalid")
    record = record_envelope.normalized[0]
    if record.get("game_id") != game_id:
        raise TrainingDataError(f"{game_id}: normalized record game ID mismatch")
    if record.get("regular_season") is None:
        raise TrainingDataError(f"{game_id}: official season type is unavailable")
    if regular_season_only and record.get("regular_season") is False:
        return None
    try:
        terminal_envelope = cache.read("naver", game_date, game_id, "relay")
    except SourceCacheError as error:
        raise TrainingDataError(f"{game_id}: {error}") from error
    if terminal_envelope.normalized_hash is None:
        raise TrainingDataError(f"{game_id}: terminal relay envelope lacks verified normalization")
    if record.get("completion_status") != "final":
        raise TrainingDataError(f"{game_id}: official record is not completed")
    batting_rows = record.get("team_batting")
    pitcher_rows = record.get("pitcher_appearances")
    if not isinstance(batting_rows, Sequence) or isinstance(batting_rows, (str, bytes)) or len(batting_rows) != 2:
        raise TrainingDataError(f"{game_id}: normalized team batting rows are incomplete")
    if not isinstance(pitcher_rows, Sequence) or isinstance(pitcher_rows, (str, bytes)) or not pitcher_rows:
        raise TrainingDataError(f"{game_id}: normalized pitcher rows are incomplete")
    max_inning = max((len(row.get("inning_runs", ())) for row in batting_rows if isinstance(row, Mapping)), default=0)
    if max_inning < 5 or max_inning > 30:
        raise TrainingDataError(f"{game_id}: official inning coverage is unavailable")

    relay_rows: list[tuple[Mapping[str, Any], str]] = []
    pitch_rows: list[tuple[Mapping[str, Any], str]] = []
    page_hashes: list[str] = []
    seen_events: set[tuple[str, str]] = set()
    for inning in range(1, max_inning + 1):
        kind = f"relay-inning-{inning:02d}"
        if not cache.exists("naver", game_date, game_id, kind):
            raise TrainingDataError(f"{game_id}: missing contiguous relay inning page {inning}")
        try:
            page = cache.read("naver", game_date, game_id, kind)
        except SourceCacheError as error:
            raise TrainingDataError(f"{game_id}: {error}") from error
        if page.normalized_hash is None or dict(page.request_params) != {"inning": inning}:
            raise TrainingDataError(f"{game_id}: relay inning page {inning} is unverified or mismatched")
        page_hashes.append(page.payload_hash)
        page_relay_count = 0
        for raw in page.normalized:
            if not isinstance(raw, Mapping):
                raise TrainingDataError(f"{game_id}: normalized relay page row is invalid")
            if "game_id" in raw:
                if raw.get("game_id") != game_id or raw.get("inning") != inning:
                    raise TrainingDataError(f"{game_id}: relay inning page {inning} contains mismatched normalized rows")
                identity = ("relay", str(raw.get("source_event_id")))
                if identity in seen_events:
                    raise TrainingDataError(f"{game_id}: duplicate relay event across inning pages")
                seen_events.add(identity)
                relay_rows.append((raw, page.payload_hash))
                page_relay_count += 1
            elif "source_game_id" in raw:
                if raw.get("source_game_id") != source_game_id or raw.get("inning") != inning:
                    raise TrainingDataError(f"{game_id}: pitch row page mismatch")
                identity = ("pitch", str(raw.get("source_event_id")))
                if identity in seen_events:
                    raise TrainingDataError(f"{game_id}: duplicate pitch event across inning pages")
                seen_events.add(identity)
                pitch_rows.append((raw, page.payload_hash))
        if page_relay_count == 0:
            raise TrainingDataError(f"{game_id}: relay inning page {inning} has no normalized state rows")

    relay_rows = list(_deduplicate_terminal_states(relay_rows))
    source_hashes = tuple(sorted({schedule_envelope.payload_hash, record_envelope.payload_hash, terminal_envelope.payload_hash, *page_hashes}))
    event_times = [
        _timestamp(str(raw["event_at"]), "pitch event timestamp")
        for raw, _ in pitch_rows
        if raw.get("event_at") is not None
    ]
    if not event_times:
        raise TrainingDataError(f"{game_id}: official label availability timestamp is unavailable")
    last_observed_pitch = max(event_times)
    if last_observed_pitch < first_pitch:
        raise TrainingDataError(f"{game_id}: official relay timestamps precede first pitch")
    # Historical Naver payloads timestamp pitches but not the later terminal,
    # runner, review, or postgame rows. A 24-hour watermark keeps those labels
    # out of same-day and doubleheader features without claiming an exact end time.
    label_at = max(last_observed_pitch, first_pitch + timedelta(days=1))

    try:
        team_segments = _segments_from_cache(game_id, away, home, batting_rows, relay_rows)
    except _OfficialTerminalMismatch:
        schedule_record = ScheduleRecord(
            game_id, source_game_id, game_date, away, home,
            schedule.get("venue") if type(schedule.get("venue")) is str else None,
            first_pitch, "final",
        )
        try:
            official_batter_hits = normalize_record_batter_hits(record_envelope.payload, schedule_record)
            official_batter_totals = normalize_record_batter_totals(record_envelope.payload, schedule_record)
        except SourceValidationError as error:
            raise TrainingDataError(f"{game_id}: official batter scoring correction is unavailable: {error}") from error
        relay_rows = list(_reconcile_relay_rows(
            game_id, away, home, batting_rows, relay_rows, official_batter_hits,
            official_batter_totals, record_envelope.payload_hash,
        ))
        team_segments = _segments_from_cache(
            game_id, away, home, batting_rows, relay_rows,
        )
    pitchers = _pitchers_from_cache(game_id, away, home, pitcher_rows, relay_rows)
    bullpens = _bullpens_from_cache(game_id, away, home, batting_rows, pitchers, relay_rows)
    pitch_events = _pitch_events_from_cache(game_id, source_game_id, away, home, pitch_rows)
    return NormalizedHistoricalGame(
        "task6-normalized-v2", game_id, source_game_id, game_date, first_pitch, label_at,
        str(record.get("season_type", "regular" if record.get("regular_season") is True else "nonregular")),
        "final", away, home, source_hashes, team_segments, pitchers, bullpens, pitch_events,
    )


def _deduplicate_terminal_states(
    rows: Sequence[tuple[Mapping[str, Any], str]],
) -> tuple[tuple[Mapping[str, Any], str], ...]:
    result: list[tuple[Mapping[str, Any], str]] = []
    seen: dict[tuple[Any, ...], tuple[int, int]] = {}
    seen_cross_half: dict[tuple[Any, ...], tuple[int, str]] = {}
    for row, source_hash in rows:
        if row.get("outcome") is None:
            result.append((row, source_hash))
            continue
        bases = row.get("bases")
        if not isinstance(bases, Sequence) or isinstance(bases, (str, bytes)) or len(bases) != 3:
            raise TrainingDataError("terminal relay base state is invalid")
        description = row.get("description")
        if type(description) is not str:
            raise TrainingDataError("terminal relay description is invalid")
        fingerprint = (
            int(row["inning"]), str(row["half"]), row.get("batter_id"), str(row["outcome"]),
            row.get("pitcher_id"), " ".join(description.split()), int(row["outs"]), tuple(bases),
            row.get("away_score"), row.get("home_score"),
        )
        event_id = str(row.get("source_event_id", ""))
        match = re.fullmatch(r"\d+-(?:top|bottom)-(\d+)(?:-\d+)?", event_id)
        if match is None:
            raise TrainingDataError("terminal relay event ID lacks official sequence")
        sequence = int(match.group(1))
        cross_half_fingerprint = (
            int(row["inning"]), row.get("batter_id"), str(row["outcome"]),
            row.get("pitcher_id"), " ".join(description.split()), int(row["outs"]), tuple(bases),
            row.get("away_score"), row.get("home_score"),
        )
        previous_cross_half = seen_cross_half.get(cross_half_fingerprint)
        if (
            int(row["outs"]) == 3
            and previous_cross_half is not None
            and previous_cross_half[1] != str(row["half"])
            and abs(sequence - previous_cross_half[0]) <= 2
        ):
            continue
        seen_cross_half[cross_half_fingerprint] = (sequence, str(row["half"]))
        previous = seen.get(fingerprint)
        if previous is None:
            seen[fingerprint] = (sequence, len(result))
            result.append((row, source_hash))
        elif abs(sequence - previous[0]) <= 2:
            if sequence < previous[0]:
                result[previous[1]] = (row, source_hash)
                seen[fingerprint] = (sequence, previous[1])
        else:
            seen[fingerprint] = (sequence, len(result))
            result.append((row, source_hash))
    return tuple(result)


def _segments_from_cache(
    game_id: str,
    away: str,
    home: str,
    batting_rows: Sequence[Any],
    relay_rows: Sequence[tuple[Mapping[str, Any], str]],
    *,
    official_batter_hits: Sequence[OfficialBatterHit] | None = None,
    official_batter_totals: Sequence[OfficialBatterTotals] | None = None,
    record_source_hash: str | None = None,
) -> tuple[NormalizedTeamSegment, ...]:
    by_team = {row.get("team_id"): row for row in batting_rows if isinstance(row, Mapping)}
    if set(by_team) != {away, home}:
        raise TrainingDataError(f"{game_id}: team batting identities are incomplete")
    result: list[NormalizedTeamSegment] = []
    for team in (away, home):
        official = by_team[team]
        for required in ("hits", "walks", "hit_by_pitch", "walks_hbp", "home_runs", "gdp", "inning_runs"):
            if official.get(required) is None:
                raise TrainingDataError(f"{game_id}: official team field {required} is unavailable for {team}")
        team_rows = tuple((row, source_hash) for row, source_hash in relay_rows if row.get("batting_team_id") == team)
        team_terminal: tuple[tuple[Mapping[str, Any], str | tuple[str, ...]], ...] = tuple(
            (row, source_hash) for row, source_hash in team_rows if row.get("outcome") is not None
        )
        if not team_terminal:
            raise TrainingDataError(f"{game_id}: relay terminal outcomes are unavailable for {team}")
        inning_runs = tuple(official.get("inning_runs", ()))
        if any(value is None for value in inning_runs[:5]):
            raise TrainingDataError(f"{game_id}: first-five inning runs are unavailable for {team}")
        first = _terminal_totals(team_terminal, through_inning=5)
        full = _terminal_totals(team_terminal, through_inning=30)
        first_runs = sum(int(value) for value in inning_runs[:5])
        full_runs = _nonnegative_int(official.get("runs"), "team runs")
        if full["hits"] != official.get("hits") or full["walks"] != official.get("walks") or full["hit_by_pitch"] != official.get("hit_by_pitch") or full["home_runs"] != official.get("home_runs"):
            if official_batter_hits is None:
                raise _OfficialTerminalMismatch(f"{game_id}: relay terminal totals disagree with official record for {team}")
            if record_source_hash is None:
                raise TrainingDataError(f"{game_id}: record source hash is unavailable for scoring correction")
            team_terminal = _reconcile_terminal_hits(
                game_id, team, official, team_rows, official_batter_hits, record_source_hash,
                official_batter_totals or (),
            )
            first = _terminal_totals(team_terminal, through_inning=5)
            full = _terminal_totals(team_terminal, through_inning=30)
            if full["hits"] != official.get("hits") or full["walks"] != official.get("walks") or full["hit_by_pitch"] != official.get("hit_by_pitch") or full["home_runs"] != official.get("home_runs"):
                raise TrainingDataError(f"{game_id}: reconciled relay totals disagree with official record for {team}")
        re_observations = _re_observations(team, away, team_terminal, inning_runs)
        result.append(NormalizedTeamSegment(team, "first_five", first["hits"], first["walks"], first["hit_by_pitch"], first["extra_base_hits"], first["home_runs"], first["gdp"], first["lob"], first_runs))
        result.append(NormalizedTeamSegment(team, "full_game", int(official["hits"]), int(official["walks"]), int(official["hit_by_pitch"]), full["extra_base_hits"], int(official["home_runs"]), int(official["gdp"]), full["lob"], full_runs, re_observations))
    return tuple(result)


def _reconcile_relay_rows(
    game_id: str,
    away: str,
    home: str,
    batting_rows: Sequence[Any],
    relay_rows: Sequence[tuple[Mapping[str, Any], str]],
    official_batter_hits: Sequence[OfficialBatterHit],
    official_batter_totals: Sequence[OfficialBatterTotals],
    record_source_hash: str,
) -> tuple[tuple[Mapping[str, Any], str | tuple[str, ...]], ...]:
    by_team = {row.get("team_id"): row for row in batting_rows if isinstance(row, Mapping)}
    if set(by_team) != {away, home}:
        raise TrainingDataError(f"{game_id}: team batting identities are incomplete for relay reconciliation")
    reconciled: list[tuple[Mapping[str, Any], str | tuple[str, ...]]] = [
        (row, source_hash) for row, source_hash in relay_rows if row.get("outcome") is None
    ]
    for team in (away, home):
        team_rows = tuple((row, source_hash) for row, source_hash in relay_rows if row.get("batting_team_id") == team)
        reconciled.extend(_reconcile_terminal_hits(
            game_id, team, by_team[team], team_rows, official_batter_hits,
            record_source_hash, official_batter_totals,
        ))

    def relay_order(item: tuple[Mapping[str, Any], str | tuple[str, ...]]) -> tuple[int, int, int, str]:
        row = item[0]
        event_id = str(row.get("source_event_id", ""))
        match = re.match(r"^(\d+)-(top|bottom)-(\d+)", event_id)
        if match is None:
            raise TrainingDataError(f"{game_id}: reconciled relay event ID is invalid")
        return (int(match.group(1)), 0 if match.group(2) == "top" else 1, int(match.group(3)), event_id)

    return tuple(sorted(reconciled, key=relay_order))


def _reconcile_terminal_hits(
    game_id: str,
    team: str,
    official: Mapping[str, Any],
    team_rows: Sequence[tuple[Mapping[str, Any], str]],
    official_batter_hits: Sequence[OfficialBatterHit],
    record_source_hash: str,
    official_batter_totals: Sequence[OfficialBatterTotals] = (),
) -> tuple[tuple[Mapping[str, Any], tuple[str, ...]], ...]:
    entries: list[tuple[float, Mapping[str, Any], tuple[str, ...]]] = [
        (float(index), row, (source_hash,))
        for index, (row, source_hash) in enumerate(team_rows)
        if row.get("outcome") is not None
    ]
    totals_by_player = {
        row.source_player_id: row
        for row in official_batter_totals
        if row.team_id == team
    }
    remove_entries: set[int] = set()
    for player_id, player_totals in totals_by_player.items():
        for category, expected_count in (("at_bat", player_totals.at_bats + player_totals.sacrifices), ("walk", player_totals.walks)):
            observed_indexes = [
                index for index, (_, row, _) in enumerate(entries)
                if row.get("batter_id") == player_id
                and ((category == "at_bat" and row.get("outcome") in _AT_BAT_OUTCOMES) or row.get("outcome") == category)
            ]
            excess = len(observed_indexes) - expected_count
            if excess <= 0:
                continue
            duplicate_groups: dict[tuple[Any, ...], list[int]] = defaultdict(list)
            for index in observed_indexes:
                row = entries[index][1]
                duplicate_groups[(
                    row.get("inning"), row.get("half"), row.get("batter_id"), row.get("outcome"),
                    row.get("pitcher_id"), " ".join(str(row.get("description", "")).split()),
                    row.get("outs"), tuple(row.get("bases", ())), row.get("away_score"), row.get("home_score"),
                )].append(index)
            removable = sorted(
                (index for indexes in duplicate_groups.values() for index in indexes[1:]),
                reverse=True,
            )
            if len(removable) != excess:
                raise TrainingDataError(f"{game_id}: excess official terminal outcomes are not exact duplicates for {team} {player_id}")
            remove_entries.update(removable)
    if remove_entries:
        entries = [entry for index, entry in enumerate(entries) if index not in remove_entries]
    totals = _terminal_totals(tuple((row, hashes) for _, row, hashes in entries), through_inning=30)
    if any(totals[name] != official.get(name) for name in ("walks", "hit_by_pitch", "home_runs")):
        raise TrainingDataError(f"{game_id}: non-hit relay totals cannot be reconciled for {team}")

    expected = Counter(
        (hit.source_player_id, hit.inning, hit.outcome)
        for hit in official_batter_hits
        if hit.team_id == team
    )
    observed = Counter(
        (str(row.get("batter_id")), int(row["inning"]), str(row["outcome"]))
        for _, row, _ in entries
        if row.get("outcome") in _HITS
    )
    if observed - expected:
        raise TrainingDataError(f"{game_id}: relay has hits absent from official batter scoring for {team}")
    missing = list((expected - observed).elements())
    if len(missing) != int(official.get("hits")) - totals["hits"]:
        raise TrainingDataError(f"{game_id}: official batter hit corrections are not exact for {team}")

    used_entries: set[int] = set()
    used_boundaries: set[int] = set()
    for batter_id, inning, outcome in sorted(missing, key=lambda item: (item[1], item[0], item[2])):
        error_candidates = [
            index for index, (_, row, _) in enumerate(entries)
            if index not in used_entries
            and row.get("batter_id") == batter_id
            and row.get("inning") == inning
            and row.get("outcome") == "error"
        ]
        boundary_candidates: list[tuple[int, int]] = []
        leading_candidates: list[int] = []
        expected_bases = {
            "single": (True, False, False),
            "double": (False, True, False),
            "triple": (False, False, True),
        }.get(outcome)
        if expected_bases is not None:
            index = 0
            while index < len(team_rows):
                row = team_rows[index][0]
                if row.get("batter_id") != batter_id or row.get("inning") != inning:
                    index += 1
                    continue
                start = index
                while index + 1 < len(team_rows) and team_rows[index + 1][0].get("batter_id") == batter_id and team_rows[index + 1][0].get("inning") == inning:
                    index += 1
                end = index
                if end + 1 < len(team_rows):
                    group = team_rows[start:end + 1]
                    before = group[0][0]
                    after = team_rows[end + 1][0]
                    same_half = after.get("inning") == inning and after.get("half") == before.get("half")
                    no_terminal = all(item[0].get("outcome") is None for item in group)
                    score_fields = ("away_score", "home_score")
                    exact_boundary = (
                        same_half and no_terminal and end not in used_boundaries
                        and tuple(before.get("bases", ())) == (False, False, False)
                        and tuple(after.get("bases", ())) == expected_bases
                        and before.get("outs") == after.get("outs")
                        and all(before.get(name) == after.get(name) for name in score_fields)
                        and before.get("pitcher_id") == after.get("pitcher_id")
                        and any(item[0].get("event_at") is not None for item in group)
                    )
                    if exact_boundary:
                        boundary_candidates.append((end, end + 1))
                index += 1
            if inning == 1:
                first_index = next((index for index, (row, _) in enumerate(team_rows) if row.get("inning") == inning), None)
                if first_index is not None:
                    first_row = team_rows[first_index][0]
                    if (
                        first_row.get("batter_id") != batter_id
                        and first_row.get("outs") == 0
                        and tuple(first_row.get("bases", ())) == expected_bases
                        and first_row.get("away_score") == 0
                        and first_row.get("home_score") == 0
                        and type(first_row.get("pitcher_id")) is str
                    ):
                        leading_candidates.append(first_index)
        if len(error_candidates) + len(boundary_candidates) + len(leading_candidates) != 1:
            raise TrainingDataError(f"{game_id}: official hit correction is ambiguous for {team} {batter_id} inning {inning}")
        provenance: tuple[str, ...]
        if error_candidates:
            entry_index = error_candidates[0]
            order, row, hashes = entries[entry_index]
            corrected = dict(row)
            corrected["outcome"] = outcome
            provenance = tuple(sorted({*hashes, record_source_hash}))
            entries[entry_index] = (order, corrected, provenance)
            used_entries.add(entry_index)
        elif boundary_candidates:
            end, after_index = boundary_candidates[0]
            last_row, relay_hash = team_rows[end]
            after = team_rows[after_index][0]
            corrected = dict(after)
            corrected.update({
                "source_event_id": f"{last_row.get('source_event_id')}-official",
                "batter_id": batter_id,
                "description": "official batter hit scoring correction",
                "event_at": last_row.get("event_at"),
                "outcome": outcome,
            })
            provenance = tuple(sorted({relay_hash, record_source_hash}))
            entries.append((after_index - 0.5, corrected, provenance))
            used_boundaries.add(end)
        else:
            after_index = leading_candidates[0]
            after, relay_hash = team_rows[after_index]
            corrected = dict(after)
            corrected.update({
                "source_event_id": f"{after.get('source_event_id')}-official-leading",
                "batter_id": batter_id,
                "description": "official batter hit inning-start correction",
                "event_at": None,
                "outcome": outcome,
            })
            provenance = tuple(sorted({relay_hash, record_source_hash}))
            entries.append((after_index - 0.5, corrected, provenance))

    entries.sort(key=lambda item: item[0])
    reconciled = tuple((row, hashes) for _, row, hashes in entries)
    final_totals = _terminal_totals(reconciled, through_inning=30)
    if final_totals["hits"] != official.get("hits"):
        raise TrainingDataError(f"{game_id}: official hit correction count is inconsistent for {team}")
    return reconciled


def _terminal_totals(rows: Sequence[tuple[Mapping[str, Any], str | tuple[str, ...]]], *, through_inning: int) -> dict[str, int]:
    selected = tuple(row for row, _ in rows if int(row["inning"]) <= through_inning)
    outcomes = Counter(str(row.get("outcome")) for row in selected)
    lob = 0
    for row in selected:
        if row.get("outs") == 3:
            bases = row.get("bases")
            if not isinstance(bases, Sequence) or isinstance(bases, (str, bytes)) or len(bases) != 3:
                raise TrainingDataError("terminal relay base state is invalid")
            lob += sum(value is True for value in bases)
    return {
        "hits": sum(outcomes[name] for name in _HITS),
        "walks": outcomes["walk"],
        "hit_by_pitch": outcomes["hit_by_pitch"],
        "extra_base_hits": outcomes["double"] + outcomes["triple"] + outcomes["home_run"],
        "home_runs": outcomes["home_run"],
        "gdp": outcomes["double_play"],
        "lob": lob,
    }


def _re_observations(
    team: str,
    away: str,
    rows: Sequence[tuple[Mapping[str, Any], str | tuple[str, ...]]],
    inning_runs: Sequence[int | None],
) -> tuple[RunExpectancyObservation, ...]:
    grouped: dict[int, list[tuple[Mapping[str, Any], str]]] = defaultdict(list)
    for row, source_hash in rows:
        grouped[int(row["inning"])].append((row, source_hash))
    observations: list[RunExpectancyObservation] = []
    cumulative = 0
    for inning in sorted(grouped):
        inning_total = inning_runs[inning - 1] if inning - 1 < len(inning_runs) else None
        if inning_total is None:
            raise TrainingDataError("run-expectancy inning score is unavailable")
        previous_outs = 0
        previous_bases = (False, False, False)
        previous_score = cumulative
        final_score = cumulative + inning_total
        for row, source_hash in grouped[inning]:
            source_hashes = (source_hash,) if type(source_hash) is str else tuple(source_hash)
            observations.append(RunExpectancyObservation(
                previous_outs,
                sum((1 << index) for index, occupied in enumerate(previous_bases) if occupied),
                final_score - previous_score,
                source_hashes,
            ))
            bases = row.get("bases")
            if not isinstance(bases, Sequence) or isinstance(bases, (str, bytes)) or len(bases) != 3 or any(type(value) is not bool for value in bases):
                raise TrainingDataError("run-expectancy relay base state is unavailable")
            previous_bases = tuple(bases)  # type: ignore[assignment]
            previous_outs = int(row["outs"])
            score_value = row.get("away_score" if team == away else "home_score")
            if type(score_value) is not int:
                raise TrainingDataError("run-expectancy relay score state is unavailable")
            previous_score = score_value
        cumulative = final_score
    return tuple(observations)


def _pitchers_from_cache(
    game_id: str,
    away: str,
    home: str,
    pitcher_rows: Sequence[Any],
    relay_rows: Sequence[tuple[Mapping[str, Any], str]],
) -> tuple[NormalizedPitcher, ...]:
    result: list[NormalizedPitcher] = []
    ordered_relay = tuple(row for row, _ in relay_rows)
    for raw in pitcher_rows:
        if not isinstance(raw, Mapping):
            raise TrainingDataError(f"{game_id}: normalized pitcher row is invalid")
        required = ("team_id", "source_player_id", "player_name", "starter", "outs", "runs", "batters_faced", "pitches", "hits", "walks", "hit_by_pitch", "home_runs", "strikeouts")
        if any(raw.get(name) is None for name in required):
            raise TrainingDataError(f"{game_id}: required official pitcher statistic is unavailable")
        starter = raw["starter"]
        first_index = next((index for index, row in enumerate(ordered_relay) if row.get("pitcher_id") == raw["source_player_id"]), None)
        if first_index is None:
            raise TrainingDataError(f"{game_id}: relay entry evidence is unavailable for pitcher {raw['source_player_id']}")
        first = ordered_relay[first_index]
        entry = None if starter else int(first["inning"])
        inherited = None
        role = "starter"
        tier = ("rotation",)
        leverage = "medium"
        if not starter:
            previous = ordered_relay[first_index - 1] if first_index > 0 and ordered_relay[first_index - 1].get("inning") == first.get("inning") and ordered_relay[first_index - 1].get("half") == first.get("half") else None
            bases = previous.get("bases") if previous is not None else (False, False, False)
            inherited = sum(value is True for value in bases)
            role = "long" if entry <= 5 else "middle" if entry <= 7 else "setup" if entry == 8 else "closer"
            tier = (f"official-entry-inning-{entry}",)
            away_score = first.get("away_score")
            home_score = first.get("home_score")
            margin = abs(away_score - home_score) if type(away_score) is int and type(home_score) is int else 99
            leverage = "high" if margin <= 2 and inherited else "medium" if margin <= 3 else "low"
        result.append(NormalizedPitcher(
            team_id=str(raw["team_id"]),
            source_player_id=str(raw["source_player_id"]),
            player_name=str(raw["player_name"]),
            starter=bool(starter),
            outs=int(raw["outs"]),
            batters_faced=int(raw["batters_faced"]),
            pitches=int(raw["pitches"]),
            hits=int(raw["hits"]),
            walks=int(raw["walks"]),
            hit_by_pitch=int(raw["hit_by_pitch"]),
            home_runs=int(raw["home_runs"]),
            strikeouts=int(raw["strikeouts"]),
            runs=int(raw["runs"]),
            entry_inning=entry,
            inherited_runners=inherited,
            role=role,
            tier_evidence=tier,
            leverage_band=leverage,
        ))
    return tuple(result)


def _bullpens_from_cache(
    game_id: str,
    away: str,
    home: str,
    batting_rows: Sequence[Any],
    pitchers: Sequence[NormalizedPitcher],
    relay_rows: Sequence[tuple[Mapping[str, Any], str]],
) -> tuple[NormalizedBullpen, ...]:
    """Build innings 5-9 scoreboard exposure, not official charged pitcher runs.

    Runs and outs are official score/out transitions at terminal plate
    appearances while a nonstarter is active. Retained state rows after the
    final terminal may close a game-ending transition such as a walk-off wild
    pitch where no later plate appearance exists. This deliberately includes
    inherited-run conversion as bullpen segment effect and slices appearances
    that cross segment bounds.
    """
    batting = {row.get("team_id"): row for row in batting_rows if isinstance(row, Mapping)}
    starter_ids = {row.source_player_id for row in pitchers if row.starter}
    pitchers_by_id = {row.source_player_id: row for row in pitchers}
    result: list[NormalizedBullpen] = []
    for pitching_team, opponent in ((away, home), (home, away)):
        state_rows = [
            row for row, _ in relay_rows
            if 5 <= int(row["inning"]) <= 9
            and (home if row.get("half") == "top" else away) == pitching_team
            and type(row.get("away_score")) is int
            and type(row.get("home_score")) is int
        ]
        outs_by_pitcher: Counter[str] = Counter()
        runs = 0
        reliever_ids: set[str] = set()
        inning_runs = batting[opponent].get("inning_runs", ())
        if not isinstance(inning_runs, Sequence) or isinstance(inning_runs, (str, bytes)):
            raise TrainingDataError(f"{game_id}: innings 5-9 scoring is unavailable")
        grouped: dict[tuple[int, str], list[Mapping[str, Any]]] = defaultdict(list)
        for row in state_rows:
            grouped[(int(row["inning"]), str(row["half"]))].append(row)
        for (inning, _half), rows in sorted(grouped.items()):
            terminal_indexes = [index for index, row in enumerate(rows) if row.get("outcome") is not None]
            if not terminal_indexes:
                continue
            last_terminal = terminal_indexes[-1]
            previous_score = sum(int(value) for value in inning_runs[: inning - 1] if value is not None)
            if inning - 1 >= len(inning_runs) or inning_runs[inning - 1] is None:
                raise TrainingDataError(f"{game_id}: inning {inning} score is unavailable")
            previous_outs = 0
            expected_final_score = previous_score + int(inning_runs[inning - 1])
            score_field = "away_score" if opponent == away else "home_score"
            checkpoints = [row for row in rows if row.get("outcome") is not None]
            if checkpoints[-1].get(score_field) != expected_final_score:
                for row in rows[last_terminal + 1:]:
                    checkpoints.append(row)
                    if row.get(score_field) == expected_final_score:
                        break
            for row in checkpoints:
                current_outs = int(row["outs"])
                current_score = row.get("away_score" if opponent == away else "home_score")
                if type(current_score) is not int or current_score < previous_score or current_outs < previous_outs:
                    raise TrainingDataError(f"{game_id}: ordered bullpen scoreboard state is invalid")
                pitcher_id = row.get("pitcher_id")
                state_changed = current_outs != previous_outs or current_score != previous_score
                terminal = row.get("outcome") is not None
                if (state_changed or terminal) and (type(pitcher_id) is not str or pitcher_id not in pitchers_by_id):
                    raise TrainingDataError(f"{game_id}: active pitcher is unresolved in bullpen segment")
                if type(pitcher_id) is str and pitcher_id in pitchers_by_id and pitcher_id not in starter_ids:
                    outs_by_pitcher[pitcher_id] += current_outs - previous_outs
                    runs += current_score - previous_score
                    if state_changed or terminal:
                        reliever_ids.add(pitcher_id)
                previous_outs = current_outs
                previous_score = current_score
            if previous_score != expected_final_score:
                raise TrainingDataError(f"{game_id}: bullpen scoreboard state disagrees with official inning runs")
        roles = Counter(row.role for row in pitchers if row.source_player_id in reliever_ids)
        outs = sum(outs_by_pitcher.values())
        leverage = max((row.leverage_band for row in pitchers if row.source_player_id in reliever_ids), key={"low": 0, "medium": 1, "high": 2}.get, default="low")
        result.append(NormalizedBullpen(pitching_team, outs, runs, tuple(sorted(roles.items())), leverage))
    return tuple(result)


def _pitch_events_from_cache(
    game_id: str,
    source_game_id: str,
    away: str,
    home: str,
    pitch_rows: Sequence[tuple[Mapping[str, Any], str]],
) -> tuple[NormalizedPitchEvent, ...]:
    result: list[NormalizedPitchEvent] = []
    for raw, source_hash in pitch_rows:
        if raw.get("result") not in _OPPORTUNITIES:
            continue
        half = raw.get("half")
        team = away if half == "top" else home if half == "bottom" else None
        if team is None:
            raise TrainingDataError(f"{game_id}: normalized pitch half is invalid")
        if raw.get("source_game_id") != source_game_id:
            raise TrainingDataError(f"{game_id}: normalized pitch source game ID mismatch")
        result.append(NormalizedPitchEvent(
            game_id, str(raw["source_event_id"]),
            None if raw.get("event_at") is None else _timestamp(str(raw["event_at"]), "pitch event timestamp"),
            team, _safe_id(raw.get("batter_id"), "batter ID"), _safe_id(raw.get("pitcher_id"), "pitcher ID"),
            None if raw.get("pitch_type") is None else str(raw["pitch_type"]),
            None if raw.get("velocity_band") is None else str(raw["velocity_band"]),
            str(raw["result"]), (source_hash,),
        ))
    return tuple(sorted(result, key=lambda row: (row.event_at or datetime.max.replace(tzinfo=KST), row.source_event_id)))


def parse_normalized_game(raw: Any) -> NormalizedHistoricalGame:
    _reject_market(raw)
    if type(raw) is not dict:
        raise TrainingDataError("normalized game must be an object")
    unknown = set(raw) - _HISTORY_FIELDS
    missing = _HISTORY_FIELDS - set(raw)
    if unknown:
        raise TrainingDataError(f"normalized game has unknown fields: {sorted(unknown)}")
    if missing:
        raise TrainingDataError(f"normalized game is missing fields: {sorted(missing)}")
    if raw["schema_version"] != "task6-normalized-v2":
        raise TrainingDataError("normalized game schema_version is invalid")
    game_id = _game_id(raw["game_id"])
    source_game_id = _safe_id(raw["source_game_id"], "source_game_id")
    game_date = _date(raw["game_date"], "game_date")
    first_pitch = _timestamp(raw["scheduled_first_pitch"], "scheduled_first_pitch")
    label_at = _timestamp(raw["label_available_at"], "label_available_at")
    if first_pitch.date() != game_date:
        raise TrainingDataError("game_date does not match scheduled_first_pitch")
    if label_at < first_pitch:
        raise TrainingDataError("label_available_at cannot precede scheduled_first_pitch")
    season_type = _choice(raw["season_type"], "season_type", {"regular", "preseason", "postseason"})
    completion = _choice(raw["completion_status"], "completion_status", {"final", "cancelled", "incomplete"})
    away = _team_id(raw["away_team_id"])
    home = _team_id(raw["home_team_id"])
    if away == home:
        raise TrainingDataError("game teams must be distinct")
    source_hashes = _hashes(raw["source_hashes"], "source_hashes")

    segments = tuple(_parse_team_segment(value, source_hashes) for value in _list(raw["team_segments"], "team_segments", 4_000))
    pitchers = tuple(_parse_pitcher(value, {away, home}) for value in _list(raw["pitchers"], "pitchers", 1_000))
    bullpens = tuple(_parse_bullpen(value, {away, home}) for value in _list(raw["bullpens"], "bullpens", 100))
    events = tuple(_parse_pitch_event(value, {away, home}, game_id, source_hashes) for value in _list(raw["pitch_events"], "pitch_events", 50_000))
    return NormalizedHistoricalGame(
        raw["schema_version"], game_id, source_game_id, game_date, first_pitch, label_at,
        season_type, completion, away, home, source_hashes, segments, pitchers, bullpens, events,
    )


def _parse_team_segment(value: Any, source_hashes: tuple[str, ...]) -> NormalizedTeamSegment:
    if type(value) is not list or len(value) not in (10, 11):
        raise TrainingDataError("team segment must contain 10 or 11 fields")
    team = _team_id(value[0])
    segment = _choice(value[1], "segment_id", {"first_five", "full_game"})
    numbers = tuple(_nonnegative_int(item, "team segment statistic") for item in value[2:10])
    observations: tuple[RunExpectancyObservation, ...] = ()
    if len(value) == 11:
        if segment != "full_game":
            raise TrainingDataError("RE observations are allowed only on full_game segments")
        observations = tuple(_parse_re_observation(item, source_hashes) for item in _list(value[10], "RE observations", 100_000))
    return NormalizedTeamSegment(team, segment, *numbers, observations)


def _parse_re_observation(value: Any, source_hashes: tuple[str, ...]) -> RunExpectancyObservation:
    if type(value) is not list or len(value) != 3:
        raise TrainingDataError("RE observation must contain outs, base mask, and runs-to-end")
    outs = _bounded_int(value[0], "RE outs", 0, 2)
    mask = _bounded_int(value[1], "RE base mask", 0, 7)
    runs = _bounded_int(value[2], "RE runs-to-end", 0, 30)
    return RunExpectancyObservation(outs, mask, runs, source_hashes)


def _parse_pitcher(value: Any, teams: set[str]) -> NormalizedPitcher:
    if type(value) is not list or len(value) != 18:
        raise TrainingDataError("pitcher row must contain exactly 18 fields")
    team = _team_id(value[0])
    if team not in teams:
        raise TrainingDataError("pitcher team is not scheduled")
    player_id = _safe_id(value[1], "source player ID")
    name = _bounded_text(value[2], "player name")
    if type(value[3]) is not bool:
        raise TrainingDataError("pitcher starter must be boolean")
    stats = tuple(_nonnegative_int(item, "pitcher statistic") for item in value[4:13])
    entry = None if value[13] is None else _bounded_int(value[13], "entry inning", 1, 30)
    inherited = None if value[14] is None else _bounded_int(value[14], "inherited runners", 0, 3)
    role = _bounded_text(value[15], "role")
    evidence = tuple(_bounded_text(item, "tier evidence") for item in _list(value[16], "tier evidence", 20))
    leverage = _choice(value[17], "leverage band", {"low", "medium", "high"})
    return NormalizedPitcher(team, player_id, name, value[3], *stats, entry, inherited, role, evidence, leverage)


def _parse_bullpen(value: Any, teams: set[str]) -> NormalizedBullpen:
    if type(value) is not list or len(value) != 5:
        raise TrainingDataError("bullpen row must contain exactly 5 fields")
    team = _team_id(value[0])
    if team not in teams:
        raise TrainingDataError("bullpen team is not scheduled")
    mixture = tuple((_bounded_text(item[0], "role"), _positive_int(item[1], "role count")) for item in _list(value[3], "role mixture", 20) if type(item) is list and len(item) == 2)
    if len(mixture) != len(value[3]):
        raise TrainingDataError("role mixture entries must contain role and count")
    return NormalizedBullpen(team, _nonnegative_int(value[1], "bullpen outs"), _nonnegative_int(value[2], "bullpen runs"), tuple(sorted(mixture)), _choice(value[4], "leverage band", {"low", "medium", "high"}))


def _parse_pitch_event(value: Any, teams: set[str], game_id: str, source_hashes: tuple[str, ...]) -> NormalizedPitchEvent:
    if type(value) is not list or len(value) != 8:
        raise TrainingDataError("pitch event must contain exactly 8 fields")
    team = _team_id(value[2])
    if team not in teams:
        raise TrainingDataError("pitch event batting team is not scheduled")
    return NormalizedPitchEvent(
        game_id, _safe_id(value[0], "source event ID"),
        None if value[1] is None else _timestamp(value[1], "pitch event timestamp"), team,
        _safe_id(value[3], "batter ID"), _safe_id(value[4], "pitcher ID"),
        None if value[5] is None else _bounded_text(value[5], "pitch type"),
        None if value[6] is None else _bounded_text(value[6], "velocity band"),
        _bounded_text(value[7], "pitch result").lower(),
        source_hashes,
    )


def build_training_rows(games: Iterable[NormalizedHistoricalGame], *, regular_season_only: bool = False) -> TrainingDataset:
    game_rows = tuple(games)
    if not game_rows or any(type(game) is not NormalizedHistoricalGame for game in game_rows):
        raise TrainingDataError("training builder requires normalized historical games")
    if len({game.game_id for game in game_rows}) != len(game_rows):
        raise TrainingDataError("duplicate normalized game ID")
    ordered = tuple(sorted(game_rows, key=lambda game: (game.scheduled_first_pitch, game.game_id)))
    exclusions: Counter[str] = Counter()
    eligible: list[NormalizedHistoricalGame] = []
    for game in ordered:
        if game.completion_status != "final":
            exclusions[game.completion_status] += 1
            continue
        if regular_season_only and not game.regular_season:
            exclusions[game.season_type] += 1
            continue
        _validate_complete_game_contract(game)
        eligible.append(game)

    starters: list[StarterAppearanceRow] = []
    teams: list[TeamGameSegmentRow] = []
    relievers: list[RelieverAppearanceRow] = []
    bullpens: list[BullpenSegmentRow] = []
    for game in eligible:
        prior_games = tuple(item for item in eligible if item.game_id != game.game_id and item.label_available_at < game.scheduled_first_pitch)
        baseline = datetime(game.game_date.year, 1, 1, tzinfo=KST)
        for pitcher in game.pitchers:
            prior_pitchers = tuple(
                (prior, appearance)
                for prior in prior_games
                for appearance in prior.pitchers
                if appearance.source_player_id == pitcher.source_player_id and appearance.starter == pitcher.starter
            )
            evidence = _evidence(prior for prior, _ in prior_pitchers)
            feature_as_of = max((item.label_available_at for item in evidence), default=baseline)
            source_hashes = _combined_hashes(game.source_hashes, *(item.source_hashes for item in evidence))
            player_id = f"naver-player:{pitcher.source_player_id}"
            common = dict(
                schema_version=SCHEMA_VERSION, game_id=game.game_id, team_id=pitcher.team_id,
                player_id=player_id, source_player_id=pitcher.source_player_id,
                id_mapping_contract=ID_MAPPING_CONTRACT, game_date=game.game_date,
                scheduled_first_pitch=game.scheduled_first_pitch, feature_as_of=feature_as_of,
                label_available_at=game.label_available_at, source_hashes=source_hashes,
                feature_schema_hash=FEATURE_SCHEMA_HASH, regular_season=game.regular_season,
                completion_status=game.completion_status,
            )
            if pitcher.starter:
                feature = StarterFeatures(
                    len(prior_pitchers), sum(row.outs for _, row in prior_pitchers),
                    sum(row.batters_faced for _, row in prior_pitchers), sum(row.hits for _, row in prior_pitchers),
                    sum(row.walks_hbp for _, row in prior_pitchers), sum(row.home_runs for _, row in prior_pitchers),
                    sum(row.strikeouts for _, row in prior_pitchers), sum(row.runs for _, row in prior_pitchers), evidence,
                )
                labels = StarterLabels(
                    pitcher.outs, pitcher.batters_faced, pitcher.hits, pitcher.walks, pitcher.hit_by_pitch,
                    pitcher.walks_hbp, pitcher.home_runs, pitcher.strikeouts, pitcher.runs,
                    pitcher.outs < 12, pitcher.outs < 15, pitcher.outs < 18,
                )
                starters.append(StarterAppearanceRow(
                    row_family="starter-appearance", natural_key=f"{game.game_id}:starter:{player_id}",
                    segment_id="starter", features=feature, labels=labels, **common,
                ))
            else:
                if pitcher.entry_inning is None or pitcher.inherited_runners is None:
                    raise TrainingDataError("reliever labels require entry inning and inherited runners")
                feature = RelieverFeatures(
                    len(prior_pitchers), sum(row.outs for _, row in prior_pitchers), sum(row.runs for _, row in prior_pitchers),
                    sum(row.inherited_runners or 0 for _, row in prior_pitchers), evidence,
                )
                labels = RelieverLabels(pitcher.role, pitcher.tier_evidence, pitcher.entry_inning, pitcher.pitches, pitcher.inherited_runners, pitcher.runs)
                relievers.append(RelieverAppearanceRow(
                    row_family="reliever-appearance", natural_key=f"{game.game_id}:reliever:{player_id}",
                    segment_id=f"reliever:{player_id}", features=feature, labels=labels, **common,
                ))

        for segment in game.team_segments:
            prior_segments = tuple(
                (prior, item) for prior in prior_games for item in prior.team_segments
                if item.team_id == segment.team_id and item.segment_id == segment.segment_id
            )
            evidence = _evidence(prior for prior, _ in prior_segments)
            response = _response_features(prior_games, segment.team_id, game.scheduled_first_pitch)
            feature_times = [item.label_available_at for item in evidence]
            if response[7] is not None:
                feature_times.append(response[7])
            feature_as_of = max(feature_times, default=baseline)
            source_hashes = _combined_hashes(game.source_hashes, *(item.source_hashes for item in evidence), response[5])
            feature = TeamGameFeatures(
                len(prior_segments), sum(item.traffic for _, item in prior_segments), sum(item.runs for _, item in prior_segments),
                evidence, response[0], response[1], response[2], response[3], response[5], response[6], response[4],
            )
            labels = TeamGameLabels(
                segment.traffic, segment.hits, segment.walks, segment.hit_by_pitch, segment.extra_base_hits,
                segment.home_runs, segment.gdp, segment.lob, segment.runs, segment.re_observations,
            )
            teams.append(TeamGameSegmentRow(
                SCHEMA_VERSION, "team-game-segment", f"{game.game_id}:team:{segment.team_id}:{segment.segment_id}",
                game.game_id, segment.team_id, None, None, segment.segment_id, ID_MAPPING_CONTRACT,
                game.game_date, game.scheduled_first_pitch, feature_as_of, game.label_available_at, source_hashes,
                FEATURE_SCHEMA_HASH, game.regular_season, game.completion_status, feature, labels,
            ))

        for bullpen in game.bullpens:
            prior_bullpens = tuple((prior, item) for prior in prior_games for item in prior.bullpens if item.team_id == bullpen.team_id)
            evidence = _evidence(prior for prior, _ in prior_bullpens)
            feature_as_of = max((item.label_available_at for item in evidence), default=baseline)
            feature = BullpenFeatures(len(prior_bullpens), sum(item.outs for _, item in prior_bullpens), sum(item.runs for _, item in prior_bullpens), evidence)
            labels = BullpenLabels(bullpen.outs, bullpen.outs / 3.0, bullpen.role_mixture, bullpen.runs, bullpen.leverage_band)
            bullpens.append(BullpenSegmentRow(
                SCHEMA_VERSION, "bullpen-segment", f"{game.game_id}:bullpen:{bullpen.team_id}:innings-5-9",
                game.game_id, bullpen.team_id, None, None, "innings-5-9", ID_MAPPING_CONTRACT,
                game.game_date, game.scheduled_first_pitch, feature_as_of, game.label_available_at,
                _combined_hashes(game.source_hashes, *(item.source_hashes for item in evidence)), FEATURE_SCHEMA_HASH,
                game.regular_season, game.completion_status, feature, labels,
            ))

    dataset = _dataset_from_rows((*starters, *teams, *relievers, *bullpens))
    return TrainingDataset(
        dataset.starter_appearances, dataset.team_game_segments, dataset.reliever_appearances,
        dataset.bullpen_segments, dataset.training_hash, tuple(sorted(exclusions.items())),
    )


def _validate_complete_game_contract(game: NormalizedHistoricalGame) -> None:
    scheduled = {game.away_team_id, game.home_team_id}
    segment_keys = {(item.team_id, item.segment_id) for item in game.team_segments}
    if segment_keys != {(team, segment) for team in scheduled for segment in ("first_five", "full_game")}:
        raise TrainingDataError(f"completed game {game.game_id} lacks exact team segment coverage")
    if len(segment_keys) != len(game.team_segments):
        raise TrainingDataError(f"completed game {game.game_id} has duplicate team segments")
    if {row.team_id for row in game.bullpens} != scheduled or len(game.bullpens) != 2:
        raise TrainingDataError(f"completed game {game.game_id} lacks exact bullpen coverage")
    player_ids = [row.source_player_id for row in game.pitchers]
    if len(player_ids) != len(set(player_ids)):
        raise TrainingDataError(f"completed game {game.game_id} has duplicate pitcher IDs")
    for team in scheduled:
        rows = tuple(row for row in game.pitchers if row.team_id == team)
        if sum(row.starter for row in rows) != 1:
            raise TrainingDataError(f"completed game {game.game_id} lacks exact starter coverage")


def _response_features(games: Sequence[NormalizedHistoricalGame], team_id: str, first_pitch: datetime) -> tuple[tuple[ResponseFeature, ...], tuple[ResponseFeature, ...], str, str | None, int, tuple[str, ...], tuple[str, ...], datetime | None]:
    eligible_games = tuple(
        game
        for game in games
        if game.regular_season
        and game.completion_status == "final"
        and game.label_available_at < first_pitch
    )
    opportunities = tuple(
        event
        for game in eligible_games
        for event in game.pitch_events
        if event.batting_team_id == team_id and event.result in _OPPORTUNITIES
    )
    missing_times = tuple(event for event in opportunities if event.event_at is None)
    relevant = tuple(sorted(
        (event for event in opportunities if event.event_at is not None and event.event_at < first_pitch),
        key=lambda event: (event.event_at, event.game_id, event.source_event_id),
    ))
    considered = (*relevant, *missing_times)
    event_hashes = tuple(sorted(canonical_json_hash(event.canonical_data()) for event in considered))
    source_hashes = tuple(sorted({value for event in considered for value in event.source_hashes}))
    source_game_ids = {event.game_id for event in considered}
    latest_label = max((game.label_available_at for game in eligible_games if game.game_id in source_game_ids), default=None)
    if missing_times:
        return (), (), "unavailable", "relay_pitch_timestamp_missing", len(considered), source_hashes, event_hashes, latest_label
    if not relevant:
        return (), (), "unavailable", "no_prior_relay_pitch_events", 0, (), (), None
    if any(event.pitch_type is None or event.velocity_band is None for event in relevant):
        return (), (), "unavailable", "relay_pitch_metadata_missing", len(relevant), source_hashes, event_hashes, latest_label
    pitch: dict[str, list[int]] = {}
    velocity: dict[str, list[int]] = {}
    for event in relevant:
        hit = int(event.result in _HITS)
        for target, label in ((pitch, event.pitch_type), (velocity, event.velocity_band)):
            assert label is not None
            target.setdefault(label, [0, 0])
            target[label][0] += 1
            target[label][1] += hit
    return (
        tuple(ResponseFeature(label, count, hits / count) for label, (count, hits) in sorted(pitch.items())),
        tuple(ResponseFeature(label, count, hits / count) for label, (count, hits) in sorted(velocity.items())),
        "available", None, len(relevant), source_hashes, event_hashes, latest_label,
    )


def _evidence(games: Iterable[NormalizedHistoricalGame]) -> tuple[FeatureEvidence, ...]:
    unique = {game.game_id: game for game in games}
    return tuple(FeatureEvidence(game.game_id, game.label_available_at, game.source_hashes) for game in sorted(unique.values(), key=lambda item: (item.label_available_at, item.game_id)))


def validate_training_rows(rows: Iterable[TrainingRow]) -> tuple[TrainingRow, ...]:
    result = tuple(rows)
    if len(result) > MAX_ROWS:
        raise TrainingDataError("training row count exceeds maximum")
    seen: set[str] = set()
    allowed_types = (StarterAppearanceRow, TeamGameSegmentRow, RelieverAppearanceRow, BullpenSegmentRow)
    for row in result:
        if type(row) not in allowed_types:
            raise TrainingDataError("unknown training row type")
        _reject_market(row)
        if row.natural_key in seen:
            raise TrainingDataError(f"duplicate natural key: {row.natural_key}")
        seen.add(row.natural_key)
        if row.schema_version != SCHEMA_VERSION or row.feature_schema_hash != FEATURE_SCHEMA_HASH:
            raise TrainingDataError("training row schema hash/version mismatch")
        _game_id(row.game_id)
        _team_id(row.team_id)
        if type(row.game_date) is not date or not row.game_id.startswith(row.game_date.strftime("%Y%m%d") + "-"):
            raise TrainingDataError("game_date must match the canonical game_id")
        _aware_kst(row.scheduled_first_pitch, "scheduled_first_pitch")
        _aware_kst(row.feature_as_of, "feature_as_of")
        if row.scheduled_first_pitch.date() != row.game_date:
            raise TrainingDataError("scheduled_first_pitch date must match game_date")
        if row.feature_as_of >= row.scheduled_first_pitch:
            raise TrainingDataError("feature_as_of must be strictly before scheduled_first_pitch")
        _aware_kst(row.label_available_at, "label_available_at")
        if row.label_available_at < row.scheduled_first_pitch:
            raise TrainingDataError("label_available_at cannot precede first pitch")
        if row.id_mapping_contract != ID_MAPPING_CONTRACT:
            raise TrainingDataError("id_mapping_contract is invalid")
        if type(row.regular_season) is not bool:
            raise TrainingDataError("regular_season must be a boolean")
        if row.completion_status != "final":
            raise TrainingDataError("completion_status must be final")
        if row.source_hashes != tuple(sorted(set(row.source_hashes))) or not row.source_hashes:
            raise TrainingDataError("source hashes must be sorted, unique, and nonempty")
        _hashes(row.source_hashes, "source_hashes")
        if type(row) is StarterAppearanceRow:
            _validate_starter_row(row)
        elif type(row) is TeamGameSegmentRow:
            _validate_team_row(row)
        elif type(row) is RelieverAppearanceRow:
            _validate_reliever_row(row)
        else:
            assert type(row) is BullpenSegmentRow
            _validate_bullpen_row(row)
        prior = _validate_prior_evidence(row)
        for evidence in prior:
            if evidence.game_id == row.game_id:
                raise TrainingDataError("current game label cannot enter its own features")
            if evidence.label_available_at >= row.scheduled_first_pitch:
                raise TrainingDataError("feature source label_available_at must be strictly before scheduled_first_pitch")
            if any(value not in row.source_hashes for value in evidence.source_hashes):
                raise TrainingDataError("feature evidence source hashes must be represented in row source_hashes")
        if prior and row.feature_as_of < max(item.label_available_at for item in prior):
            raise TrainingDataError("feature_as_of cannot precede prior evidence")
    return result


def _validate_prior_evidence(row: TrainingRow) -> tuple[FeatureEvidence, ...]:
    prior = row.features.prior_evidence
    if type(prior) is not tuple or any(type(item) is not FeatureEvidence for item in prior):
        raise TrainingDataError("prior_evidence must contain strict FeatureEvidence rows")
    keys: list[tuple[datetime, str]] = []
    for item in prior:
        try:
            _game_id(item.game_id)
        except TrainingDataError as error:
            raise TrainingDataError("evidence game_id is missing or invalid") from error
        _aware_kst(item.label_available_at, "evidence label_available_at")
        _hashes(item.source_hashes, "evidence source_hashes")
        keys.append((item.label_available_at, item.game_id))
    if len({item.game_id for item in prior}) != len(prior) or keys != sorted(keys):
        raise TrainingDataError("prior_evidence must be unique and deterministically sorted")
    return prior


def _validate_player_identity(row: StarterAppearanceRow | RelieverAppearanceRow) -> None:
    source_player_id = _safe_id(row.source_player_id, "source player ID")
    if row.player_id != f"naver-player:{source_player_id}":
        raise TrainingDataError("canonical player mapping is inconsistent")


def _validate_starter_row(row: StarterAppearanceRow) -> None:
    if row.row_family != "starter-appearance":
        raise TrainingDataError("starter row family is invalid")
    _validate_player_identity(row)
    if row.segment_id != "starter":
        raise TrainingDataError("starter segment is invalid")
    if row.natural_key != f"{row.game_id}:starter:{row.player_id}":
        raise TrainingDataError("starter natural key is invalid")
    if type(row.features) is not StarterFeatures or type(row.labels) is not StarterLabels:
        raise TrainingDataError("starter feature/label structures are invalid")
    features = row.features
    for name in (
        "prior_appearances", "prior_outs", "prior_batters_faced", "prior_hits",
        "prior_walks_hbp", "prior_home_runs", "prior_strikeouts", "prior_runs",
    ):
        _bounded_int(getattr(features, name), f"starter {name}", 0, 1_000_000)
    if features.prior_appearances != len(features.prior_evidence):
        raise TrainingDataError("starter prior_appearances must match prior_evidence")
    _validate_zero_prior_aggregates(
        features.prior_appearances,
        (
            features.prior_outs,
            features.prior_batters_faced,
            features.prior_hits,
            features.prior_walks_hbp,
            features.prior_home_runs,
            features.prior_strikeouts,
            features.prior_runs,
        ),
        "starter",
    )
    if (
        features.prior_home_runs > features.prior_hits
        or features.prior_strikeouts > features.prior_outs
        or features.prior_hits + features.prior_walks_hbp > features.prior_batters_faced
        or features.prior_outs > features.prior_batters_faced
        or features.prior_batters_faced < features.prior_appearances
    ):
        raise TrainingDataError("starter prior aggregates are incoherent")
    labels = row.labels
    for name in ("outs", "hits", "walks", "hit_by_pitch", "walks_hbp", "home_runs", "strikeouts", "runs"):
        _bounded_int(getattr(labels, name), f"starter {name}", 0, 1_000_000)
    _bounded_int(labels.batters_faced, "starter batters_faced", 1, 1_000_000)
    if labels.walks_hbp != labels.walks + labels.hit_by_pitch:
        raise TrainingDataError("starter walks_hbp must equal walks plus hit_by_pitch")
    if labels.home_runs > labels.hits or labels.hits + labels.walks_hbp > labels.batters_faced:
        raise TrainingDataError("starter hit/batters_faced labels are incoherent")
    if labels.outs > labels.batters_faced * 3 or labels.strikeouts > labels.outs:
        raise TrainingDataError("starter outs/strikeouts labels are incoherent")
    exits = (labels.exit_before_4, labels.exit_before_5, labels.exit_before_6)
    if any(type(value) is not bool for value in exits) or exits != (labels.outs < 12, labels.outs < 15, labels.outs < 18):
        raise TrainingDataError("starter exit flags are incoherent")


def _validate_team_row(row: TeamGameSegmentRow) -> None:
    if row.row_family != "team-game-segment":
        raise TrainingDataError("team-game row family is invalid")
    if row.player_id is not None or row.source_player_id is not None:
        raise TrainingDataError("team-game player IDs must be null")
    if row.segment_id not in {"first_five", "full_game"}:
        raise TrainingDataError("team-game segment is invalid")
    if row.natural_key != f"{row.game_id}:team:{row.team_id}:{row.segment_id}":
        raise TrainingDataError("team-game natural key is invalid")
    if type(row.features) is not TeamGameFeatures or type(row.labels) is not TeamGameLabels:
        raise TrainingDataError("team-game feature/label structures are invalid")
    features = row.features
    for name in ("prior_games", "prior_traffic", "prior_runs", "pitch_response_event_count"):
        _bounded_int(getattr(features, name), f"team-game {name}", 0, 1_000_000)
    if features.prior_games != len(features.prior_evidence):
        raise TrainingDataError("team-game prior_games must match prior_evidence")
    _validate_zero_prior_aggregates(
        features.prior_games,
        (features.prior_traffic, features.prior_runs),
        "team-game",
    )
    _validate_response_rows(features.pitch_responses, "pitch")
    _validate_response_rows(features.velocity_responses, "velocity")
    response_sources = _optional_hashes(features.pitch_response_source_hashes, "pitch response source hashes")
    response_events = _optional_hashes(features.pitch_response_event_hashes, "pitch response event hashes")
    if any(value not in row.source_hashes for value in response_sources):
        raise TrainingDataError("pitch response source hashes must be represented in row source_hashes")
    if features.pitch_response_event_count != len(response_events):
        raise TrainingDataError("pitch response event count must match unique event hashes")
    if features.pitch_response_quality == "available":
        if features.pitch_response_unavailable_reason is not None or not features.pitch_responses or not features.velocity_responses:
            raise TrainingDataError("available pitch response structure is incoherent")
        if features.pitch_response_event_count <= 0 or not response_sources or not response_events:
            raise TrainingDataError("available pitch response evidence is incomplete")
        if (
            sum(item.opportunities for item in features.pitch_responses) != features.pitch_response_event_count
            or sum(item.opportunities for item in features.velocity_responses) != features.pitch_response_event_count
        ):
            raise TrainingDataError("pitch response event count must match pitch and velocity opportunities")
    elif features.pitch_response_quality == "unavailable":
        if features.pitch_response_unavailable_reason not in {
            "no_prior_relay_pitch_events", "relay_pitch_timestamp_missing", "relay_pitch_metadata_missing",
        }:
            raise TrainingDataError("pitch response unavailable reason is invalid")
        if features.pitch_responses or features.velocity_responses:
            raise TrainingDataError("unavailable pitch response values must be empty")
        if features.pitch_response_unavailable_reason == "no_prior_relay_pitch_events":
            if features.pitch_response_event_count or response_sources or response_events:
                raise TrainingDataError("no-prior pitch response evidence must be empty")
        elif features.pitch_response_event_count <= 0 or not response_sources or not response_events:
            raise TrainingDataError("unavailable pitch response evidence is incomplete")
    else:
        raise TrainingDataError("pitch response quality is invalid")
    labels = row.labels
    for name in ("traffic", "hits", "walks", "hit_by_pitch", "extra_base_hits", "home_runs", "gdp", "lob", "runs"):
        _bounded_int(getattr(labels, name), f"team-game {name}", 0, 1_000_000)
    if labels.traffic != labels.hits + labels.walks + labels.hit_by_pitch:
        raise TrainingDataError("team-game traffic must equal hits plus walks plus hit_by_pitch")
    if labels.home_runs > labels.extra_base_hits or labels.extra_base_hits > labels.hits:
        raise TrainingDataError("team-game hit labels are incoherent")
    if type(labels.re_observations) is not tuple:
        raise TrainingDataError("team-game RE observations must be a tuple")
    for observation in labels.re_observations:
        if type(observation) is not RunExpectancyObservation:
            raise TrainingDataError("team-game RE observation structure is invalid")
        _bounded_int(observation.outs, "RE outs", 0, 2)
        _bounded_int(observation.base_mask, "RE base_mask", 0, 7)
        _bounded_int(observation.runs_to_end, "RE runs_to_end", 0, 100)
        hashes = _hashes(observation.source_hashes, "RE source_hashes")
        if any(value not in row.source_hashes for value in hashes):
            raise TrainingDataError("RE source hashes must be represented in row source_hashes")


def _validate_response_rows(rows: Any, label: str) -> None:
    if type(rows) is not tuple or any(type(item) is not ResponseFeature for item in rows):
        raise TrainingDataError(f"{label} response structure is invalid")
    labels: list[str] = []
    for item in rows:
        labels.append(_bounded_text(item.label, f"{label} response label"))
        _bounded_int(item.opportunities, f"{label} response opportunities", 1, 1_000_000)
        if type(item.avg) is not float or not math.isfinite(item.avg) or not 0.0 <= item.avg <= 1.0:
            raise TrainingDataError(f"{label} response avg must be a finite probability")
    if labels != sorted(set(labels)):
        raise TrainingDataError(f"{label} responses must be unique and sorted")


def _validate_reliever_row(row: RelieverAppearanceRow) -> None:
    if row.row_family != "reliever-appearance":
        raise TrainingDataError("reliever row family is invalid")
    _validate_player_identity(row)
    if row.segment_id != f"reliever:{row.player_id}":
        raise TrainingDataError("reliever segment is invalid")
    if row.natural_key != f"{row.game_id}:reliever:{row.player_id}":
        raise TrainingDataError("reliever natural key is invalid")
    if type(row.features) is not RelieverFeatures or type(row.labels) is not RelieverLabels:
        raise TrainingDataError("reliever feature/label structures are invalid")
    for name in ("prior_appearances", "prior_outs", "prior_runs", "prior_inherited_runners"):
        _bounded_int(getattr(row.features, name), f"reliever {name}", 0, 1_000_000)
    if row.features.prior_appearances != len(row.features.prior_evidence):
        raise TrainingDataError("reliever prior_appearances must match prior_evidence")
    _validate_zero_prior_aggregates(
        row.features.prior_appearances,
        (row.features.prior_outs, row.features.prior_runs, row.features.prior_inherited_runners),
        "reliever",
    )
    if row.features.prior_inherited_runners > row.features.prior_appearances * 3:
        raise TrainingDataError("reliever prior aggregates are incoherent")
    labels = row.labels
    _bounded_text(labels.role, "reliever role")
    if type(labels.tier_evidence) is not tuple or not labels.tier_evidence or len(labels.tier_evidence) > 20:
        raise TrainingDataError("reliever tier_evidence must be a nonempty bounded tuple")
    tier_evidence: list[str] = []
    for item in labels.tier_evidence:
        tier_evidence.append(_bounded_text(item, "reliever tier evidence"))
    if tier_evidence != sorted(set(tier_evidence)):
        raise TrainingDataError("reliever tier_evidence must be unique and sorted")
    _bounded_int(labels.entry_inning, "reliever entry_inning", 1, 30)
    _bounded_int(labels.pitches, "reliever pitches", 0, 1_000_000)
    _bounded_int(labels.inherited_runners, "reliever inherited_runners", 0, 3)
    _bounded_int(labels.runs, "reliever runs", 0, 1_000_000)


def _validate_bullpen_row(row: BullpenSegmentRow) -> None:
    if row.row_family != "bullpen-segment":
        raise TrainingDataError("bullpen row family is invalid")
    if row.player_id is not None or row.source_player_id is not None:
        raise TrainingDataError("bullpen player IDs must be null")
    if row.segment_id != "innings-5-9":
        raise TrainingDataError("bullpen segment is invalid")
    if row.natural_key != f"{row.game_id}:bullpen:{row.team_id}:innings-5-9":
        raise TrainingDataError("bullpen natural key is invalid")
    if type(row.features) is not BullpenFeatures or type(row.labels) is not BullpenLabels:
        raise TrainingDataError("bullpen feature/label structures are invalid")
    for name in ("prior_segments", "prior_outs", "prior_runs"):
        _bounded_int(getattr(row.features, name), f"bullpen {name}", 0, 1_000_000)
    if row.features.prior_segments != len(row.features.prior_evidence):
        raise TrainingDataError("bullpen prior_segments must match prior_evidence")
    _validate_zero_prior_aggregates(
        row.features.prior_segments,
        (row.features.prior_outs, row.features.prior_runs),
        "bullpen",
    )
    labels = row.labels
    outs = _bounded_int(labels.outs, "bullpen outs", 0, 1_000_000)
    if type(labels.innings) is not float or not math.isfinite(labels.innings) or labels.innings != outs / 3.0:
        raise TrainingDataError("bullpen innings must exactly equal outs divided by three")
    _bounded_int(labels.runs, "bullpen runs", 0, 1_000_000)
    if type(labels.role_mixture) is not tuple or len(labels.role_mixture) > 20:
        raise TrainingDataError("bullpen role_mixture must be a bounded tuple")
    roles: list[tuple[str, int]] = []
    for item in labels.role_mixture:
        if type(item) is not tuple or len(item) != 2:
            raise TrainingDataError("bullpen role_mixture entry is invalid")
        roles.append((_bounded_text(item[0], "bullpen role"), _bounded_int(item[1], "bullpen role count", 1, 1_000_000)))
    if roles != sorted(set(roles)):
        raise TrainingDataError("bullpen role_mixture must be unique and sorted")
    if (outs > 0 or labels.runs > 0) and not roles:
        raise TrainingDataError("bullpen exposure requires role_mixture")
    _choice(labels.leverage_band, "bullpen leverage_band", {"low", "medium", "high"})


def _validate_zero_prior_aggregates(count: int, aggregates: tuple[int, ...], label: str) -> None:
    if count == 0 and any(value != 0 for value in aggregates):
        raise TrainingDataError(f"{label} zero-prior aggregates must all be zero")


def _optional_hashes(value: Any, label: str) -> tuple[str, ...]:
    if type(value) is not tuple or len(value) > 100_000:
        raise TrainingDataError(f"{label} must be a bounded tuple")
    if not value:
        return ()
    return _hashes(value, label)


def _dataset_from_rows(rows: Iterable[TrainingRow], *, validate: bool = True) -> TrainingDataset:
    values = tuple(rows)
    if validate:
        validate_training_rows(values)
    starters = tuple(sorted((row for row in values if type(row) is StarterAppearanceRow), key=lambda row: row.natural_key))
    teams = tuple(sorted((row for row in values if type(row) is TeamGameSegmentRow), key=lambda row: row.natural_key))
    relievers = tuple(sorted((row for row in values if type(row) is RelieverAppearanceRow), key=lambda row: row.natural_key))
    bullpens = tuple(sorted((row for row in values if type(row) is BullpenSegmentRow), key=lambda row: row.natural_key))
    canonical_rows = tuple(_jsonable(row) for row in (*starters, *teams, *relievers, *bullpens))
    return TrainingDataset(starters, teams, relievers, bullpens, canonical_json_hash(canonical_rows))


_FAMILY_FILES = MappingProxyType({
    "starter-appearance": "starter-appearance-v2.parquet",
    "team-game-segment": "team-game-segment-v2.parquet",
    "reliever-appearance": "reliever-appearance-v2.parquet",
    "bullpen-segment": "bullpen-segment-v2.parquet",
})
_MANIFEST = "training-manifest-v2.json"
_PARQUET_PROVENANCE_KEY = b"model_v2.provenance"


def write_training_dataset(dataset: TrainingDataset, output_root: str | os.PathLike[str], *, builder_commit: str) -> TrainingPublication:
    if not _COMMIT.fullmatch(builder_commit):
        raise TrainingDataError("builder_commit must be a full Git SHA-1")
    if dataset.builder_commit is not None and dataset.builder_commit != builder_commit:
        raise TrainingDataError("training dataset builder_commit does not match publication builder_commit")
    validate_training_rows(dataset.all_rows)
    if dataset.training_hash != _dataset_from_rows(dataset.all_rows).training_hash:
        raise TrainingDataError("training hash does not match rows")
    excluded_counts = _manifest_counts(dict(dataset.excluded_reasons), "excluded_counts", allow_zero=False)
    if dataset.excluded_reasons != tuple(sorted(excluded_counts.items())):
        raise TrainingDataError("training excluded_reasons must be unique and sorted")
    parquet_provenance = _canonical_bytes({
        "builder_commit": builder_commit,
        "excluded_counts": excluded_counts,
    })
    root = Path(output_root)
    _prepare_output_directory(root)
    grouped = {
        "starter-appearance": dataset.starter_appearances,
        "team-game-segment": dataset.team_game_segments,
        "reliever-appearance": dataset.reliever_appearances,
        "bullpen-segment": dataset.bullpen_segments,
    }
    with tempfile.TemporaryDirectory(prefix=".training-build-", dir=root.parent) as temp:
        temp_root = Path(temp)
        file_hashes: dict[str, str] = {}
        for family, filename in _FAMILY_FILES.items():
            row_json = [_canonical_text(_jsonable(row)) for row in grouped[family]]
            table = pa.table(
                {"natural_key": [row.natural_key for row in grouped[family]], "row_json": row_json},
                schema=pa.schema(
                    [("natural_key", pa.string()), ("row_json", pa.string())],
                    metadata={_PARQUET_PROVENANCE_KEY: parquet_provenance},
                ),
            )
            target = temp_root / filename
            pq.write_table(table, target, compression="zstd", version="2.6", use_dictionary=False, write_statistics=False)
            file_hashes[filename] = _file_hash(target)
        dates = [row.game_date for row in dataset.all_rows]
        source_hashes = tuple(sorted({value for row in dataset.all_rows for value in row.source_hashes}))
        unavailable = Counter()
        for row in dataset.team_game_segments:
            if row.features.pitch_response_quality != "available":
                unavailable[row.features.pitch_response_unavailable_reason or "unknown"] += 1
        manifest = {
            "schema_version": SCHEMA_VERSION,
            "feature_schema_hash": FEATURE_SCHEMA_HASH,
            "builder_commit": builder_commit,
            "canonical_training_hash": dataset.training_hash,
            "row_counts": dataset.row_counts,
            "min_game_date": min(dates).isoformat(),
            "max_game_date": max(dates).isoformat(),
            "source_hashes": list(source_hashes),
            "file_hashes": dict(sorted(file_hashes.items())),
            "excluded_counts": excluded_counts,
            "unavailable_counts": dict(sorted(unavailable.items())),
        }
        manifest_path = temp_root / _MANIFEST
        manifest_path.write_bytes(_canonical_bytes(manifest) + b"\n")
        expected = {**file_hashes, _MANIFEST: _file_hash(manifest_path)}
        for filename, digest in expected.items():
            destination = root / filename
            if destination.exists() or destination.is_symlink():
                _require_regular_file(destination, "existing training output")
                if _file_hash(destination) != digest:
                    raise TrainingDataError(f"conflicting existing training output: {destination}")
        for filename in expected:
            destination = root / filename
            if not destination.exists():
                os.replace(temp_root / filename, destination)
        _fsync_directory(root)
    return TrainingPublication(root / _MANIFEST, dataset.training_hash, tuple(sorted(file_hashes.items())))


def read_training_dataset(
    root: str | os.PathLike[str],
    *,
    expected_builder_commit: str | None = None,
) -> TrainingDataset:
    directory = Path(root)
    _require_directory(directory, "training root")
    manifest_path = directory / _MANIFEST
    raw = _read_json(manifest_path)
    expected_fields = {
        "schema_version", "feature_schema_hash", "builder_commit", "canonical_training_hash", "row_counts",
        "min_game_date", "max_game_date", "source_hashes", "file_hashes", "excluded_counts", "unavailable_counts",
    }
    if type(raw) is not dict or set(raw) != expected_fields:
        raise TrainingDataError("training manifest fields are invalid")
    if manifest_path.read_bytes() != _canonical_bytes(raw) + b"\n":
        raise TrainingDataError("training manifest must use canonical JSON encoding")
    if raw["schema_version"] != SCHEMA_VERSION or raw["feature_schema_hash"] != FEATURE_SCHEMA_HASH:
        raise TrainingDataError("training manifest schema mismatch")
    builder_commit = raw["builder_commit"]
    if type(builder_commit) is not str or not _COMMIT.fullmatch(builder_commit):
        raise TrainingDataError("training manifest builder_commit must be a full Git SHA-1")
    if expected_builder_commit is not None:
        if type(expected_builder_commit) is not str or not _COMMIT.fullmatch(expected_builder_commit):
            raise TrainingDataError("expected active builder commit must be a full Git SHA-1")
        if builder_commit != expected_builder_commit:
            raise TrainingDataError("training manifest does not match the active builder commit")
    if type(raw["canonical_training_hash"]) is not str or not _SHA256.fullmatch(raw["canonical_training_hash"]):
        raise TrainingDataError("training manifest canonical_training_hash is invalid")
    row_counts = _manifest_counts(raw["row_counts"], "row_counts", keys=set(_FAMILY_FILES), allow_zero=True)
    source_hashes = _hashes(raw["source_hashes"], "training manifest source hashes")
    file_hashes = raw["file_hashes"]
    if type(file_hashes) is not dict or set(file_hashes) != set(_FAMILY_FILES.values()):
        raise TrainingDataError("training manifest file_hashes fields are invalid")
    if any(type(value) is not str or not _SHA256.fullmatch(value) for value in file_hashes.values()):
        raise TrainingDataError("training manifest file_hashes values are invalid")
    excluded_counts = _manifest_counts(raw["excluded_counts"], "excluded_counts", allow_zero=False)
    unavailable_counts = _manifest_counts(raw["unavailable_counts"], "unavailable_counts", allow_zero=False)
    min_game_date = _date(raw["min_game_date"], "training manifest min_game_date")
    max_game_date = _date(raw["max_game_date"], "training manifest max_game_date")
    if min_game_date > max_game_date:
        raise TrainingDataError("training manifest date range is invalid")
    rows: list[TrainingRow] = []
    for family, filename in _FAMILY_FILES.items():
        path = directory / filename
        _require_regular_file(path, "training Parquet")
        if file_hashes[filename] != _file_hash(path):
            raise TrainingDataError(f"training file hash mismatch: {filename}")
        table = pq.read_table(path, columns=["natural_key", "row_json"])
        metadata = table.schema.metadata
        if type(metadata) is not dict or set(metadata) != {_PARQUET_PROVENANCE_KEY}:
            raise TrainingDataError("training Parquet provenance metadata is invalid")
        try:
            provenance_bytes = metadata[_PARQUET_PROVENANCE_KEY]
            provenance = json.loads(provenance_bytes.decode("utf-8"), object_pairs_hook=_unique_object)
        except (UnicodeDecodeError, json.JSONDecodeError, TrainingDataError) as error:
            raise TrainingDataError("training Parquet provenance metadata is invalid") from error
        if type(provenance) is not dict or set(provenance) != {"builder_commit", "excluded_counts"}:
            raise TrainingDataError("training Parquet provenance metadata fields are invalid")
        if provenance_bytes != _canonical_bytes(provenance):
            raise TrainingDataError("training Parquet provenance metadata must be canonical")
        if provenance["builder_commit"] != builder_commit:
            raise TrainingDataError("training manifest builder_commit does not match Parquet provenance")
        if provenance["excluded_counts"] != excluded_counts:
            raise TrainingDataError("training manifest excluded_counts do not match Parquet provenance")
        if table.num_rows > MAX_ROWS:
            raise TrainingDataError("training Parquet row count exceeds maximum")
        if table.num_rows != row_counts[family]:
            raise TrainingDataError(f"training manifest row_counts mismatch: {family}")
        for natural_key, text in zip(table["natural_key"].to_pylist(), table["row_json"].to_pylist(), strict=True):
            value = json.loads(text, object_pairs_hook=_unique_object)
            row = _row_from_json(value)
            if row.row_family != family or row.natural_key != natural_key:
                raise TrainingDataError("training Parquet row identity mismatch")
            rows.append(row)
    dataset = _dataset_from_rows(rows)
    if dataset.training_hash != raw["canonical_training_hash"]:
        raise TrainingDataError("canonical training hash mismatch")
    if dataset.row_counts != row_counts:
        raise TrainingDataError("training manifest row_counts mismatch")
    dates = [row.game_date for row in dataset.all_rows]
    if not dates or min(dates) != min_game_date or max(dates) != max_game_date:
        raise TrainingDataError("training manifest date summaries do not match rows")
    actual_source_hashes = tuple(sorted({value for row in dataset.all_rows for value in row.source_hashes}))
    if source_hashes != actual_source_hashes:
        raise TrainingDataError("training manifest source hashes do not match rows")
    actual_unavailable = _training_unavailable_counts(dataset)
    if unavailable_counts != actual_unavailable:
        raise TrainingDataError("training manifest unavailable_counts do not match rows")
    return TrainingDataset(
        dataset.starter_appearances, dataset.team_game_segments, dataset.reliever_appearances,
        dataset.bullpen_segments, dataset.training_hash,
        tuple(sorted(excluded_counts.items())), builder_commit,
    )


def _manifest_counts(
    value: Any,
    label: str,
    *,
    keys: set[str] | None = None,
    allow_zero: bool,
) -> dict[str, int]:
    if type(value) is not dict or len(value) > 100:
        raise TrainingDataError(f"training manifest {label} must be a bounded object")
    if keys is not None and set(value) != keys:
        raise TrainingDataError(f"training manifest {label} fields are invalid")
    result: dict[str, int] = {}
    minimum = 0 if allow_zero else 1
    for key, count in value.items():
        if type(key) is not str or not key or len(key) > 128:
            raise TrainingDataError(f"training manifest {label} key is invalid")
        if type(count) is not int or not minimum <= count <= MAX_ROWS:
            raise TrainingDataError(f"training manifest {label} count is invalid")
        result[key] = count
    return result


def _training_unavailable_counts(dataset: TrainingDataset) -> dict[str, int]:
    counts = Counter(
        row.features.pitch_response_unavailable_reason or "unknown"
        for row in dataset.team_game_segments
        if row.features.pitch_response_quality != "available"
    )
    return dict(sorted(counts.items()))


def _row_from_json(raw: Any) -> TrainingRow:
    if type(raw) is not dict:
        raise TrainingDataError("training row JSON must be an object")
    family = raw.get("row_family")
    row_type: type[TrainingRow]
    feature_type: Any
    label_type: Any
    if family == "starter-appearance":
        row_type, feature_type, label_type = StarterAppearanceRow, StarterFeatures, StarterLabels
    elif family == "team-game-segment":
        row_type, feature_type, label_type = TeamGameSegmentRow, TeamGameFeatures, TeamGameLabels
    elif family == "reliever-appearance":
        row_type, feature_type, label_type = RelieverAppearanceRow, RelieverFeatures, RelieverLabels
    elif family == "bullpen-segment":
        row_type, feature_type, label_type = BullpenSegmentRow, BullpenFeatures, BullpenLabels
    else:
        raise TrainingDataError("unknown training row family")
    if set(raw) != {field.name for field in fields(row_type)}:
        raise TrainingDataError("training row fields are invalid")
    converted = dict(raw)
    converted["game_date"] = _date(raw["game_date"], "game_date")
    for key in ("scheduled_first_pitch", "feature_as_of", "label_available_at"):
        converted[key] = _timestamp(raw[key], key)
    converted["source_hashes"] = tuple(raw["source_hashes"])
    converted["features"] = _feature_from_json(feature_type, raw["features"])
    converted["labels"] = _labels_from_json(label_type, raw["labels"])
    return row_type(**converted)


def _feature_from_json(feature_type: Any, raw: dict[str, Any]) -> Any:
    if type(raw) is not dict or set(raw) != {field.name for field in fields(feature_type)}:
        raise TrainingDataError("training feature fields are invalid")
    values = dict(raw)
    if "prior_evidence" in values:
        evidence_rows = _json_list(values["prior_evidence"], "prior_evidence", MAX_GAMES)
        evidence: list[FeatureEvidence] = []
        for item in evidence_rows:
            item = _json_object(item, {"game_id", "label_available_at", "source_hashes"}, "prior evidence fields")
            hashes = _json_list(item["source_hashes"], "prior evidence source_hashes", 100_000)
            evidence.append(FeatureEvidence(
                item["game_id"],
                _timestamp(item["label_available_at"], "evidence timestamp"),
                tuple(hashes),
            ))
        values["prior_evidence"] = tuple(evidence)
    for name in ("pitch_responses", "velocity_responses"):
        if name in values:
            response_rows = _json_list(values[name], name, 1_000)
            responses: list[ResponseFeature] = []
            for item in response_rows:
                item = _json_object(item, {"label", "opportunities", "avg"}, "response fields")
                responses.append(ResponseFeature(item["label"], item["opportunities"], item["avg"]))
            values[name] = tuple(responses)
    for name in ("pitch_response_source_hashes", "pitch_response_event_hashes"):
        if name in values:
            values[name] = tuple(_json_list(values[name], name, 100_000))
    return feature_type(**values)


def _labels_from_json(label_type: Any, raw: dict[str, Any]) -> Any:
    if type(raw) is not dict or set(raw) != {field.name for field in fields(label_type)}:
        raise TrainingDataError("training label fields are invalid")
    values = dict(raw)
    for name in ("tier_evidence",):
        if name in values:
            values[name] = tuple(_json_list(values[name], name, 20))
    if "role_mixture" in values:
        mixture_rows = _json_list(values["role_mixture"], "role_mixture", 20)
        mixture: list[tuple[Any, Any]] = []
        for item in mixture_rows:
            if type(item) is not list or len(item) != 2:
                raise TrainingDataError("role_mixture entry must contain exactly two values")
            mixture.append((item[0], item[1]))
        values["role_mixture"] = tuple(mixture)
    if "re_observations" in values:
        observation_rows = _json_list(values["re_observations"], "re_observations", MAX_ROWS)
        observations: list[RunExpectancyObservation] = []
        for item in observation_rows:
            item = _json_object(
                item,
                {"outs", "base_mask", "runs_to_end", "source_hashes"},
                "RE observation fields",
            )
            observations.append(RunExpectancyObservation(
                item["outs"], item["base_mask"], item["runs_to_end"],
                tuple(_json_list(item["source_hashes"], "RE source_hashes", 100_000)),
            ))
        values["re_observations"] = tuple(observations)
    return label_type(**values)


def _json_object(value: Any, expected: set[str], label: str) -> dict[str, Any]:
    if type(value) is not dict or set(value) != expected:
        raise TrainingDataError(f"{label} are invalid")
    return value


def _json_list(value: Any, label: str, maximum: int) -> list[Any]:
    if type(value) is not list or len(value) > maximum:
        raise TrainingDataError(f"{label} must be a bounded JSON array")
    return value


def _combined_hashes(*groups: Iterable[str]) -> tuple[str, ...]:
    return tuple(sorted({value for group in groups for value in group}))


def _jsonable(value: Any) -> Any:
    if is_dataclass(value):
        return {field.name: _jsonable(getattr(value, field.name)) for field in fields(value)}
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))}
    if isinstance(value, (tuple, list)):
        return [_jsonable(item) for item in value]
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Path):
        return str(value)
    if value is None or type(value) in (str, int, float, bool):
        if type(value) is float and not math.isfinite(value):
            raise TrainingDataError("non-finite number is not allowed")
        return value
    raise TrainingDataError(f"unsupported canonical value: {type(value).__name__}")


def _reject_market(value: Any, path: str = "root") -> None:
    if is_dataclass(value):
        value = {field.name: getattr(value, field.name) for field in fields(value)}
    if isinstance(value, Mapping):
        for key, item in value.items():
            normalized = str(key).strip().lower().replace("-", "_")
            if any(term.replace("-", "_") in normalized for term in _MARKET_TERMS):
                raise TrainingDataError(f"market/odds field is forbidden at {path}.{key}")
            _reject_market(item, f"{path}.{key}")
    elif isinstance(value, (tuple, list)):
        for index, item in enumerate(value):
            _reject_market(item, f"{path}[{index}]")
    elif type(value) is str:
        normalized = value.strip().lower().replace("-", "_")
        if normalized in {term.replace("-", "_") for term in _MARKET_TERMS}:
            raise TrainingDataError(f"market/odds value is forbidden at {path}")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise TrainingDataError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _hashes(value: Any, label: str) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)) or len(value) > 100_000:
        raise TrainingDataError(f"{label} must be a bounded sequence")
    rows = tuple(value)
    if not rows or any(type(item) is not str or not _SHA256.fullmatch(item) for item in rows):
        raise TrainingDataError(f"{label} must contain verified sha256 values")
    if rows != tuple(sorted(set(rows))):
        raise TrainingDataError(f"{label} must be sorted and unique")
    return rows


def _timestamp(value: Any, label: str) -> datetime:
    if type(value) is not str:
        raise TrainingDataError(f"{label} must be an ISO timestamp")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as error:
        raise TrainingDataError(f"{label} must be an ISO timestamp") from error
    return _aware_kst(parsed, label)


def _aware_kst(value: datetime, label: str) -> datetime:
    if type(value) is not datetime or value.tzinfo is None or value.utcoffset() != timedelta(hours=9):
        raise TrainingDataError(f"{label} must include timezone-aware KST +09:00")
    return value


def _date(value: Any, label: str) -> date:
    if type(value) is not str:
        raise TrainingDataError(f"{label} must be an ISO date")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as error:
        raise TrainingDataError(f"{label} must be an ISO date") from error
    if parsed.isoformat() != value:
        raise TrainingDataError(f"{label} must be an ISO date")
    return parsed


def _game_id(value: Any) -> str:
    if type(value) is not str or not _GAME_ID.fullmatch(value):
        raise TrainingDataError("game_id is missing or invalid")
    return value


def _team_id(value: Any) -> str:
    value = _safe_id(value, "team ID")
    if value.upper() != value:
        raise TrainingDataError("team ID must be canonical uppercase")
    return value


def _safe_id(value: Any, label: str) -> str:
    if type(value) is not str or not _SAFE_ID.fullmatch(value):
        raise TrainingDataError(f"{label} is missing or invalid")
    return value


def _bounded_text(value: Any, label: str) -> str:
    if type(value) is not str or not value.strip() or len(value) > 256:
        raise TrainingDataError(f"{label} must be bounded nonempty text")
    return value.strip()


def _choice(value: Any, label: str, choices: set[str]) -> str:
    value = _bounded_text(value, label)
    if value not in choices:
        raise TrainingDataError(f"{label} is invalid")
    return value


def _list(value: Any, label: str, maximum: int) -> list[Any]:
    if type(value) is not list or len(value) > maximum:
        raise TrainingDataError(f"{label} must be a bounded list")
    return value


def _nonnegative_int(value: Any, label: str) -> int:
    return _bounded_int(value, label, 0, 1_000_000)


def _positive_int(value: Any, label: str) -> int:
    return _bounded_int(value, label, 1, 1_000_000)


def _bounded_int(value: Any, label: str, minimum: int, maximum: int) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise TrainingDataError(f"{label} must be an integer from {minimum} to {maximum}")
    return value


def _canonical_bytes(value: Any) -> bytes:
    return json.dumps(_jsonable(value), ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _canonical_text(value: Any) -> str:
    return _canonical_bytes(value).decode("utf-8")


def _file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def _read_json(path: Path) -> Any:
    _require_regular_file(path, "JSON artifact")
    if path.stat().st_size > MAX_HISTORY_BYTES:
        raise TrainingDataError("JSON artifact exceeds size limit")
    try:
        return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_object)
    except (UnicodeDecodeError, json.JSONDecodeError, TrainingDataError) as error:
        raise TrainingDataError(f"invalid JSON artifact: {error}") from error


def _prepare_output_directory(path: Path) -> None:
    if path.is_symlink():
        raise TrainingDataError("training output root cannot be a symlink")
    if path.exists() and not path.is_dir():
        raise TrainingDataError("training output root must be a directory")
    if path.parent.exists() and path.parent.is_symlink():
        raise TrainingDataError("training output parent cannot be a symlink")
    path.mkdir(parents=True, exist_ok=True)


def _require_regular_file(path: Path, label: str) -> None:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError as error:
        raise TrainingDataError(f"{label} does not exist: {path}") from error
    if stat.S_ISLNK(mode) or not stat.S_ISREG(mode):
        raise TrainingDataError(f"{label} must be a regular non-symlink file: {path}")


def _require_directory(path: Path, label: str) -> None:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError as error:
        raise TrainingDataError(f"{label} does not exist: {path}") from error
    if stat.S_ISLNK(mode) or not stat.S_ISDIR(mode):
        raise TrainingDataError(f"{label} must be a non-symlink directory: {path}")


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


__all__ = [
    "FEATURE_SCHEMA_HASH", "BullpenSegmentRow", "NormalizedHistoricalGame", "RunExpectancyObservation",
    "StarterAppearanceRow", "TeamGameSegmentRow", "TrainingDataError", "TrainingDataset",
    "build_training_rows", "load_normalized_history", "parse_normalized_game", "read_training_dataset",
    "validate_training_rows", "write_training_dataset",
]
