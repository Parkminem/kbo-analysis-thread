"""Canonical immutable training units for KBO model V2."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, fields, is_dataclass
from datetime import date, datetime, timedelta, timezone
import hashlib
import heapq
import json
import math
import os
from pathlib import Path
import re
import stat
import time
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
from analysis_tools.model_v2.training_store import (
    RootHandle,
    TrainingStoreError,
    hash_descriptor as _hash_open_descriptor,
    open_directory_at as _open_secure_directory_at,
    open_regular_at as _open_secure_regular_at,
    publication_lock as _secure_publication_lock,
    publication_read_lock as _secure_publication_read_lock,
    read_descriptor as _read_open_descriptor,
    validate_regular_descriptor as _validate_regular_descriptor,
    verify_entry as _verify_open_entry,
)


KST = timezone(timedelta(hours=9))
SCHEMA_VERSION = "2.0"
RUN_CONVERSION_MINIMUM_TRAINING_ROWS = 24
RUN_CONVERSION_MINIMUM_VISUAL_PLAYERS = 7
RUN_CONVERSION_MAX_COUNT = 10_000_000
TRAINING_LOGICAL_SCHEMA_VERSION = "3.0"
ID_MAPPING_CONTRACT = "naver-source-player-v1"
MAX_HISTORY_BYTES = 32 * 1024 * 1024
MAX_LINE_BYTES = 2 * 1024 * 1024
MAX_GAMES = 10_000
MAX_ROWS = 250_000
MAX_PARQUET_FILE_BYTES = 1024 * 1024 * 1024
MAX_PARQUET_ROW_GROUPS = 100_000
MAX_PARQUET_CELL_BYTES = 1024 * 1024
MAX_PARQUET_BATCH_BYTES = 64 * 1024 * 1024
MAX_PARQUET_ROW_GROUP_UNCOMPRESSED_BYTES = 64 * 1024 * 1024
MAX_PARQUET_COLUMN_UNCOMPRESSED_BYTES = 32 * 1024 * 1024
MAX_PARQUET_COLUMN_VALUES = 5_000_000
PARQUET_BATCH_ROWS = 1024
CACHE_LABEL_AVAILABILITY_POLICY = "next-local-0600-after-reliable-relay-v2"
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
class NormalizedHandoffLabel:
    team_id: str
    starter_outs: int
    bridge_outs: int
    official_bridge_runs: int
    source_sha256: tuple[str, ...]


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
    label_availability_policy: str = "provided-label-availability-v1"
    label_availability_quality: str = "provided"

    @property
    def regular_season(self) -> bool:
        return self.season_type == "regular"


@dataclass(frozen=True)
class FeatureEvidence:
    game_id: str
    label_available_at: datetime
    source_hashes: tuple[str, ...]


@dataclass(frozen=True)
class EvidenceReference:
    head: str | None
    count: int

    def __bool__(self) -> bool:
        return self.count > 0

    def __len__(self) -> int:
        return self.count


@dataclass(frozen=True)
class ResponseEvidenceReference:
    head: str | None
    count: int

    def __bool__(self) -> bool:
        return self.count > 0

    def __len__(self) -> int:
        return self.count


@dataclass(frozen=True)
class SourceHashSet:
    set_hash: str
    source_hashes: tuple[str, ...]


@dataclass(frozen=True)
class EvidenceNode:
    node_hash: str
    previous_hash: str | None
    scope: str
    count: int
    game_id: str
    label_available_at: datetime
    source_set_hash: str


@dataclass(frozen=True)
class ResponseEvidenceNode:
    node_hash: str
    previous_hash: str | None
    scope: str
    count: int
    game_id: str
    source_event_id: str
    label_available_at: datetime
    event_at: datetime | None
    event_hash: str
    source_set_hash: str
    pitch_type: str | None
    velocity_band: str | None
    result: str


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
    prior_evidence: EvidenceReference


@dataclass(frozen=True)
class TeamGameFeatures:
    prior_games: int
    prior_traffic: int
    prior_runs: int
    prior_evidence: EvidenceReference
    pitch_responses: tuple[ResponseFeature, ...]
    velocity_responses: tuple[ResponseFeature, ...]
    pitch_response_quality: str
    pitch_response_unavailable_reason: str | None
    pitch_response_evidence: ResponseEvidenceReference
    pitch_response_event_count: int


@dataclass(frozen=True)
class RelieverFeatures:
    prior_appearances: int
    prior_outs: int
    prior_runs: int
    prior_inherited_runners: int
    prior_evidence: EvidenceReference


@dataclass(frozen=True)
class BullpenFeatures:
    prior_segments: int
    prior_outs: int
    prior_runs: int
    prior_evidence: EvidenceReference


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
    label_availability_policy: str = "provided-label-availability-v1"
    label_availability_quality: str = "provided"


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
    label_availability_policy: str = "provided-label-availability-v1"
    label_availability_quality: str = "provided"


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
    label_availability_policy: str = "provided-label-availability-v1"
    label_availability_quality: str = "provided"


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
    label_availability_policy: str = "provided-label-availability-v1"
    label_availability_quality: str = "provided"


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
    source_hash_ledger: tuple[SourceHashSet, ...] = ()
    evidence_ledger: tuple[EvidenceNode, ...] = ()
    response_evidence_ledger: tuple[ResponseEvidenceNode, ...] = ()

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
        rows = tuple(row for row in self.all_rows if row.game_date.year <= season)
        source_ledger, evidence_ledger, response_ledger = _pruned_ledgers(self, rows)
        selected = _dataset_from_rows(
            rows, source_hash_ledger=source_ledger,
            evidence_ledger=evidence_ledger,
            response_evidence_ledger=response_ledger,
        )
        return TrainingDataset(
            selected.starter_appearances, selected.team_game_segments,
            selected.reliever_appearances, selected.bullpen_segments,
            selected.training_hash, (), self.builder_commit,
            selected.source_hash_ledger, selected.evidence_ledger, selected.response_evidence_ledger,
        )

    def with_rows(self, rows: Iterable[TrainingRow]) -> TrainingDataset:
        rows = tuple(rows)
        source_ledger, evidence_ledger, response_ledger = _pruned_ledgers(self, rows)
        selected = _dataset_from_rows(
            rows, validate=False,
            source_hash_ledger=source_ledger,
            evidence_ledger=evidence_ledger,
            response_evidence_ledger=response_ledger,
        )
        return TrainingDataset(
            selected.starter_appearances, selected.team_game_segments,
            selected.reliever_appearances, selected.bullpen_segments,
            selected.training_hash, self.excluded_reasons, self.builder_commit,
            selected.source_hash_ledger, selected.evidence_ledger, selected.response_evidence_ledger,
        )

    def resolve_prior_evidence(self, row: TrainingRow) -> tuple[FeatureEvidence, ...]:
        reference = row.features.prior_evidence
        if type(reference) is not EvidenceReference:
            raise TrainingDataError("row prior evidence is not a content-addressed reference")
        nodes = {item.node_hash: item for item in self.evidence_ledger}
        source_sets = {item.set_hash: item.source_hashes for item in self.source_hash_ledger}
        resolved: list[FeatureEvidence] = []
        current = reference.head
        while current is not None:
            node = nodes.get(current)
            if node is None:
                raise TrainingDataError("prior evidence chain head is unresolved")
            hashes = source_sets.get(node.source_set_hash)
            if hashes is None:
                raise TrainingDataError("prior evidence source set is unresolved")
            resolved.append(FeatureEvidence(node.game_id, node.label_available_at, hashes))
            current = node.previous_hash
            if len(resolved) > reference.count:
                raise TrainingDataError("prior evidence chain contains a cycle or impossible count")
        resolved.reverse()
        if len(resolved) != reference.count:
            raise TrainingDataError("prior evidence chain count mismatch")
        return tuple(resolved)

    def resolve_response_event_hashes(self, row: TeamGameSegmentRow) -> tuple[str, ...]:
        return tuple(sorted(node.event_hash for node in self._resolve_response_nodes(row)))

    def resolve_response_source_hashes(self, row: TeamGameSegmentRow) -> tuple[str, ...]:
        source_sets = {item.set_hash: item.source_hashes for item in self.source_hash_ledger}
        return tuple(sorted({value for node in self._resolve_response_nodes(row) for value in source_sets[node.source_set_hash]}))

    def _resolve_response_nodes(self, row: TeamGameSegmentRow) -> tuple[ResponseEvidenceNode, ...]:
        reference = row.features.pitch_response_evidence
        nodes = {item.node_hash: item for item in self.response_evidence_ledger}
        resolved: list[ResponseEvidenceNode] = []
        current = reference.head
        while current is not None:
            node = nodes.get(current)
            if node is None:
                raise TrainingDataError("pitch response evidence chain head is unresolved")
            resolved.append(node)
            current = node.previous_hash
            if len(resolved) > reference.count:
                raise TrainingDataError("pitch response evidence chain contains a cycle or impossible count")
        resolved.reverse()
        if len(resolved) != reference.count:
            raise TrainingDataError("pitch response evidence chain count mismatch")
        return tuple(resolved)


@dataclass(frozen=True)
class TrainingPublication:
    manifest_path: Path
    training_hash: str
    file_hashes: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class TrainingGenerationSnapshot:
    generation_id: str
    manifest_hash: str
    manifest: Mapping[str, Any]
    manifest_path: Path
    dataset: TrainingDataset


@dataclass(frozen=True)
class ReferenceTeamStatRow:
    game_id: str
    game_date: date
    label_available_at: datetime
    source_hashes: tuple[str, ...]
    feature_schema_hash: str
    regular_season: bool
    completion_status: str
    segment_id: str
    labels: TeamGameLabels


@dataclass(frozen=True)
class ReferenceBullpenStatRow:
    game_id: str
    game_date: date
    label_available_at: datetime
    source_hashes: tuple[str, ...]
    feature_schema_hash: str
    regular_season: bool
    completion_status: str
    labels: BullpenLabels


@dataclass(frozen=True)
class ReferenceTrainingDataset:
    full_game_rows: tuple[ReferenceTeamStatRow, ...]
    bullpen_rows: tuple[ReferenceBullpenStatRow, ...]
    training_hash: str
    row_count_items: tuple[tuple[str, int], ...]
    source_hashes: tuple[str, ...]
    training_first_date: date
    training_last_date: date
    builder_commit: str

    @property
    def row_counts(self) -> dict[str, int]:
        return dict(self.row_count_items)


_HISTORY_FIELDS = {
    "schema_version", "game_id", "source_game_id", "game_date", "scheduled_first_pitch",
    "label_available_at", "season_type", "completion_status", "away_team_id", "home_team_id",
    "source_hashes", "team_segments", "pitchers", "bullpens", "pitch_events",
}
_HISTORY_OPTIONAL_FIELDS = {"label_availability_policy", "label_availability_quality"}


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
    next_local_0600 = datetime.combine(first_pitch.date() + timedelta(days=1), datetime.min.time(), KST) + timedelta(hours=6)
    timing_ambiguous = (
        min(event_times) < first_pitch
        or last_observed_pitch >= next_local_0600
        or _has_ambiguous_untimed_tail(relay_rows, pitch_rows)
    )
    label_at, label_policy, label_quality = _label_availability(
        first_pitch, event_times, timing_ambiguous=timing_ambiguous,
    )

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
        label_policy, label_quality,
    )


def _deduplicate_terminal_states(
    rows: Sequence[tuple[Mapping[str, Any], str]],
) -> tuple[tuple[Mapping[str, Any], str], ...]:
    result: list[tuple[Mapping[str, Any], str]] = []
    seen: dict[tuple[Any, ...], tuple[int, int]] = {}
    seen_cross_half: dict[tuple[Any, ...], tuple[int, str]] = {}
    for row, source_hash in rows:
        if row.get("outcome") is None:
            if row.get("option_type") in {13, 23}:
                event_id = str(row.get("source_event_id", ""))
                match = re.fullmatch(r"\d+-(?:top|bottom)-(\d+)(?:-\d+)?", event_id)
                if match is None:
                    raise TrainingDataError("relay event ID lacks official sequence")
                sequence = int(match.group(1))
                repeated = False
                for previous_row, _ in reversed(result):
                    previous_id = str(previous_row.get("source_event_id", ""))
                    previous_match = re.fullmatch(r"\d+-(?:top|bottom)-(\d+)(?:-\d+)?", previous_id)
                    if previous_match is None:
                        continue
                    previous_sequence = int(previous_match.group(1))
                    if sequence - previous_sequence > 2:
                        break
                    if previous_row.get("outcome") is None:
                        continue
                    repeated = (
                        row.get("inning") == previous_row.get("inning")
                        and row.get("half") != previous_row.get("half")
                        and row.get("batter_id") == previous_row.get("batter_id")
                        and row.get("pitcher_id") == previous_row.get("pitcher_id")
                        and " ".join(str(row.get("description", "")).split())
                        == " ".join(str(previous_row.get("description", "")).split())
                        and row.get("outs") == previous_row.get("outs") == 3
                        and tuple(row.get("bases", ())) == tuple(previous_row.get("bases", ()))
                        and row.get("away_score") == previous_row.get("away_score")
                        and row.get("home_score") == previous_row.get("home_score")
                    )
                    break
                if repeated:
                    continue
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
                block_id = row.get("relay_block_id")
                trailing = result[previous[1] + 1:]
                if (
                    type(block_id) is str
                    and block_id
                    and trailing
                    and all(
                        item.get("relay_block_id") == block_id and item.get("outcome") is None
                        for item, _ in trailing
                    )
                ):
                    del result[previous[1] + 1:]
        else:
            seen[fingerprint] = (sequence, len(result))
            result.append((row, source_hash))
    return _remove_interleaved_state_replays(result)


def _remove_interleaved_state_replays(
    rows: Sequence[tuple[Mapping[str, Any], str]],
) -> tuple[tuple[Mapping[str, Any], str], ...]:
    result: list[tuple[Mapping[str, Any], str]] = []
    outs_by_half: dict[tuple[int, str], int] = defaultdict(int)
    seen_by_half: dict[tuple[int, str], set[tuple[Any, ...]]] = defaultdict(set)
    replay_detected: set[tuple[int, str]] = set()
    stale_blocks: set[str] = set()
    for row, source_hash in rows:
        key = (int(row["inning"]), str(row["half"]))
        block_id = row.get("relay_block_id")
        if type(block_id) is str and block_id in stale_blocks:
            continue
        fingerprint = (
            row.get("option_type"), row.get("batter_id"), row.get("pitcher_id"),
            " ".join(str(row.get("description", "")).split()), int(row["outs"]),
            tuple(row.get("bases", ())), row.get("away_score"), row.get("home_score"),
            row.get("outcome"),
        )
        current_outs = outs_by_half[key]
        row_outs = int(row["outs"])
        if row_outs < current_outs and row.get("option_type") != 99:
            exact_header_replay = row.get("option_type") == 0 and fingerprint in seen_by_half[key]
            if exact_header_replay:
                replay_detected.add(key)
            if key in replay_detected:
                if type(block_id) is str and block_id:
                    stale_blocks.add(block_id)
                continue
        result.append((row, source_hash))
        seen_by_half[key].add(fingerprint)
        if row_outs >= current_outs:
            outs_by_half[key] = row_outs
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
        first["lob"] = _stateful_lob(team_rows, through_inning=5)
        full["lob"] = _stateful_lob(team_rows, through_inning=30)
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
            first["lob"] = _stateful_lob(team_rows, through_inning=5)
            full["lob"] = _stateful_lob(team_rows, through_inning=30)
            if full["hits"] != official.get("hits") or full["walks"] != official.get("walks") or full["hit_by_pitch"] != official.get("hit_by_pitch") or full["home_runs"] != official.get("home_runs"):
                raise TrainingDataError(f"{game_id}: reconciled relay totals disagree with official record for {team}")
        try:
            re_observations = _re_observations(team, away, team_rows, inning_runs)
        except TrainingDataError as error:
            raise TrainingDataError(f"{game_id}: {error}") from error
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


def _stateful_lob(
    rows: Sequence[tuple[Mapping[str, Any], str | tuple[str, ...]]],
    *,
    through_inning: int,
) -> int:
    ended: dict[tuple[int, str], tuple[bool, bool, bool]] = {}
    for row, _ in rows:
        inning = int(row["inning"])
        if inning > through_inning or int(row["outs"]) != 3:
            continue
        bases = row.get("bases")
        if not isinstance(bases, Sequence) or isinstance(bases, (str, bytes)) or len(bases) != 3 or any(type(value) is not bool for value in bases):
            raise TrainingDataError("inning-ending relay base state is unavailable")
        ended[(inning, str(row["half"]))] = tuple(bases)  # type: ignore[assignment]
    return sum(sum(bases) for bases in ended.values())


def _label_availability(
    first_pitch: datetime,
    reliable_event_times: Sequence[datetime],
    *,
    timing_ambiguous: bool,
) -> tuple[datetime, str, str]:
    first_pitch = _aware_kst(first_pitch, "scheduled_first_pitch")
    if not reliable_event_times:
        raise TrainingDataError("official label availability requires a reliable relay timestamp")
    event_times = tuple(_aware_kst(value, "reliable relay timestamp") for value in reliable_event_times)
    last_event = max(event_times)
    next_local_0600 = datetime.combine(
        first_pitch.date() + timedelta(days=1), datetime.min.time(), KST,
    ) + timedelta(hours=6)
    if timing_ambiguous:
        return (
            max(last_event, next_local_0600 + timedelta(days=1)),
            "next-local-0600-plus-24h-quarantine-v2",
            "quarantined_ambiguous_relay_timing",
        )
    return (
        max(last_event, next_local_0600),
        CACHE_LABEL_AVAILABILITY_POLICY,
        "inferred_next_day_0600",
    )


def _has_ambiguous_untimed_tail(
    relay_rows: Sequence[tuple[Mapping[str, Any], Any]],
    pitch_rows: Sequence[tuple[Mapping[str, Any], Any]],
) -> bool:
    timed = tuple(
        row for row, _ in pitch_rows
        if row.get("event_at") is not None and type(row.get("inning")) is int
    )
    if not timed:
        return True
    latest_timed = max(timed, key=_relay_order)
    latest_order = _relay_order(latest_timed)
    timed_event_id = latest_timed.get("source_event_id")
    timed_relay = next(
        (row for row, _ in relay_rows if row.get("source_event_id") == timed_event_id), None,
    )
    timed_block = timed_relay.get("relay_block_id") if timed_relay is not None else None
    corroborated = None
    if timed_block is not None:
        same_block = tuple(
            row for row, _ in relay_rows if row.get("relay_block_id") == timed_block
        )
        if same_block:
            corroborated = max(same_block, key=_relay_order)
    for row, _ in pitch_rows:
        if row.get("event_at") is None and _relay_order(row) > latest_order:
            return True
    for row, _ in relay_rows:
        if row.get("event_at") is not None or _relay_order(row) <= latest_order:
            continue
        if timed_block is not None and row.get("relay_block_id") == timed_block:
            continue
        state_changed = corroborated is not None and any(
            row.get(field) != corroborated.get(field)
            for field in ("outs", "bases", "away_score", "home_score")
        )
        state_option = row.get("option_type") in {13, 14, 23, 24}
        if (
            row.get("outcome") is not None
            or row.get("option_type") == 1
            or state_changed
            or (state_option and corroborated is None)
        ):
            return True
    return False


def _relay_order(row: Mapping[str, Any]) -> tuple[int, int, int, int]:
    inning = row.get("inning")
    if type(inning) is not int:
        return (-1, -1, -1, -1)
    half = row.get("half")
    half_order = {"top": 0, "bottom": 1}.get(half, -1)
    event_id = row.get("source_event_id")
    if type(event_id) is str:
        match = re.fullmatch(r"\d+-(top|bottom)-(\d+)(?:-(\d+))?", event_id)
        if match is not None:
            return (inning, half_order, int(match.group(2)), int(match.group(3) or 0))
    return (inning, half_order, -1, -1)


def _re_observations(
    team: str,
    away: str,
    rows: Sequence[tuple[Mapping[str, Any], str | tuple[str, ...]]],
    inning_runs: Sequence[int | None],
) -> tuple[RunExpectancyObservation, ...]:
    grouped: dict[int, list[tuple[Mapping[str, Any], str | tuple[str, ...]]]] = defaultdict(list)
    for row, source_hash in rows:
        grouped[int(row["inning"])].append((row, source_hash))
    observations: list[RunExpectancyObservation] = []
    cumulative = 0
    for inning in sorted(grouped):
        inning_total = inning_runs[inning - 1] if inning - 1 < len(inning_runs) else None
        if inning_total is None:
            score_field = "away_score" if team == away else "home_score"
            administrative_only = all(
                row.get("outcome") is None
                and row.get("option_type") not in {1, 13, 14, 23, 24}
                and int(row["outs"]) == 0
                and tuple(row.get("bases", ())) == (False, False, False)
                and row.get(score_field) == cumulative
                for row, _ in grouped[inning]
            )
            if administrative_only:
                continue
            raise TrainingDataError("run-expectancy inning score is unavailable")
        final_score = cumulative + inning_total
        current_outs = 0
        current_bases = (False, False, False)
        current_score = cumulative
        current_state_hashes: tuple[str, ...] = ()
        pa_before: tuple[int, tuple[bool, bool, bool], int] | None = None
        pa_hashes: set[str] = set()
        for row, source_hash in grouped[inning]:
            hashes = (source_hash,) if type(source_hash) is str else tuple(source_hash)
            option_type = row.get("option_type")
            starts_pa = option_type in {1, 8, 13, 23} or row.get("outcome") is not None
            if pa_before is None and starts_pa:
                pa_before = (current_outs, current_bases, current_score)
                pa_hashes = set(current_state_hashes)
            if pa_before is not None:
                pa_hashes.update(hashes)
            bases = row.get("bases")
            if not isinstance(bases, Sequence) or isinstance(bases, (str, bytes)) or len(bases) != 3 or any(type(value) is not bool for value in bases):
                raise TrainingDataError("run-expectancy relay base state is unavailable")
            outs = int(row["outs"])
            score_value = row.get("away_score" if team == away else "home_score")
            if (
                current_outs == 3
                and option_type not in {1, 13, 14, 23, 24}
                and row.get("outcome") is None
                and outs == 0
                and tuple(bases) == (False, False, False)
                and score_value == current_score
            ):
                continue
            if type(score_value) is not int or outs < current_outs or score_value < current_score:
                raise TrainingDataError(
                    "run-expectancy relay state is not chronological "
                    f"(inning={inning}, event={row.get('source_event_id')}, "
                    f"outs={current_outs}->{outs}, score={current_score}->{score_value})"
                )
            state_changed = outs != current_outs or tuple(bases) != current_bases or score_value != current_score
            current_outs = outs
            current_bases = tuple(bases)  # type: ignore[assignment]
            current_score = score_value
            if state_changed:
                current_state_hashes = tuple(sorted(set(hashes)))
            if row.get("outcome") is not None:
                if pa_before is None:
                    raise TrainingDataError("plate-appearance outcome lacks a before state")
                before_outs, before_bases, before_score = pa_before
                if not 0 <= before_outs <= 2:
                    raise TrainingDataError("plate appearance starts after the half inning ended")
                observations.append(RunExpectancyObservation(
                    before_outs,
                    sum((1 << index) for index, occupied in enumerate(before_bases) if occupied),
                    final_score - before_score,
                    tuple(sorted(pa_hashes)),
                ))
                pa_before = None
                pa_hashes = set()
        if current_score != final_score:
            raise TrainingDataError("run-expectancy relay score disagrees with official inning runs")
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

    Runs and outs are every official score/out transition while a nonstarter
    is active, including steals, caught stealing, pickoffs, wild pitches, and
    other runner-only records between plate appearances. This deliberately
    includes inherited-run conversion as bullpen segment effect and slices
    appearances that cross segment bounds.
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
            previous_score = sum(int(value) for value in inning_runs[: inning - 1] if value is not None)
            if inning - 1 >= len(inning_runs) or inning_runs[inning - 1] is None:
                administrative_only = all(
                    row.get("outcome") is None
                    and int(row["outs"]) == 0
                    and row.get("away_score" if opponent == away else "home_score") == previous_score
                    for row in rows
                )
                if administrative_only:
                    continue
                raise TrainingDataError(f"{game_id}: inning {inning} score is unavailable")
            previous_outs = 0
            expected_final_score = previous_score + int(inning_runs[inning - 1])
            score_field = "away_score" if opponent == away else "home_score"
            for row in rows:
                current_outs = int(row["outs"])
                current_score = row.get(score_field)
                if (
                    previous_outs == 3
                    and row.get("option_type") not in {1, 13, 14, 23, 24}
                    and row.get("outcome") is None
                    and current_outs == 0
                    and tuple(row.get("bases", ())) == (False, False, False)
                    and current_score == previous_score
                ):
                    continue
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
        official_reliever_outs = sum(row.outs for row in pitchers if row.team_id == pitching_team and not row.starter)
        if outs > official_reliever_outs:
            raise TrainingDataError(f"{game_id}: bullpen segment outs exceed official relief exposure")
        leverage = max((row.leverage_band for row in pitchers if row.source_player_id in reliever_ids), key={"low": 0, "medium": 1, "high": 2}.get, default="low")
        result.append(NormalizedBullpen(pitching_team, outs, runs, tuple(sorted(roles.items())), leverage))
    return tuple(result)


def _handoff_labels_from_cache(
    game_id: str,
    away: str,
    home: str,
    pitchers: Sequence[NormalizedPitcher],
    relay_rows: Sequence[tuple[Mapping[str, Any], str]],
) -> tuple[NormalizedHandoffLabel, ...]:
    """Label the early bridge from first relief pitch through its exact stop."""

    pitchers_by_team: dict[str, list[NormalizedPitcher]] = defaultdict(list)
    for pitcher in pitchers:
        pitchers_by_team[pitcher.team_id].append(pitcher)
    result: list[NormalizedHandoffLabel] = []
    for pitching_team, batting_team, half in (
        (away, home, "bottom"),
        (home, away, "top"),
    ):
        team_pitchers = pitchers_by_team.get(pitching_team, [])
        if not team_pitchers:
            continue
        starters = [pitcher for pitcher in team_pitchers if pitcher.starter]
        if len(starters) != 1:
            raise TrainingDataError(f"{game_id}: handoff starter is unresolved")
        starter = starters[0]
        if starter.outs >= 15:
            continue
        reliever_ids = {
            pitcher.source_player_id for pitcher in team_pitchers if not pitcher.starter
        }
        side_rows = [
            (row, source_hash)
            for row, source_hash in relay_rows
            if row.get("half") == half
            and row.get("batting_team_id") == batting_team
            and 1 <= int(row.get("inning", 0)) <= 5
        ]
        start_index = next(
            (
                index
                for index, (row, _source_hash) in enumerate(side_rows)
                if row.get("option_type") == 1
                and row.get("pitcher_id") in reliever_ids
            ),
            None,
        )
        if start_index is None:
            raise TrainingDataError(f"{game_id}: first relief pitch is unavailable")

        start_row = side_rows[start_index][0]
        start_team_outs = (
            (int(start_row["inning"]) - 1) * 3 + int(start_row["outs"])
        )
        if start_team_outs != starter.outs:
            raise TrainingDataError(
                f"{game_id}: first relief pitch disagrees with starter outs"
            )
        score_field = "away_score" if batting_team == away else "home_score"
        baseline_score = start_row.get(score_field)
        baseline_source_hash = None
        for row, source_hash in reversed(side_rows[:start_index]):
            candidate = row.get(score_field)
            if type(candidate) is int:
                baseline_score = candidate
                baseline_source_hash = source_hash
                break
        if type(baseline_score) is not int:
            raise TrainingDataError(f"{game_id}: handoff score baseline is unavailable")

        stop_outs = min(3, 15 - starter.outs)
        previous_team_outs = starter.outs
        previous_score = baseline_score
        bridge_outs = 0
        bridge_runs = 0
        source_hashes = (
            set() if baseline_source_hash is None else {baseline_source_hash}
        )
        for row, source_hash in side_rows[start_index:]:
            team_outs = (int(row["inning"]) - 1) * 3 + int(row["outs"])
            score = row.get(score_field)
            if (
                type(score) is not int
                or team_outs < previous_team_outs
                or score < previous_score
            ):
                raise TrainingDataError(f"{game_id}: ordered handoff state is invalid")
            bridge_outs = team_outs - starter.outs
            bridge_runs = score - baseline_score
            source_hashes.add(source_hash)
            previous_team_outs = team_outs
            previous_score = score
            if bridge_outs >= stop_outs or team_outs >= 15:
                break
        if bridge_outs != stop_outs:
            raise TrainingDataError(f"{game_id}: handoff stop boundary is unavailable")
        result.append(
            NormalizedHandoffLabel(
                pitching_team,
                starter.outs,
                bridge_outs,
                bridge_runs,
                tuple(sorted(source_hashes)),
            )
        )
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
    unknown = set(raw) - _HISTORY_FIELDS - _HISTORY_OPTIONAL_FIELDS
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
        _bounded_text(raw.get("label_availability_policy", "provided-label-availability-v1"), "label availability policy"),
        _bounded_text(raw.get("label_availability_quality", "provided"), "label availability quality"),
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


@dataclass
class _AggregateState:
    scope: str
    count: int = 0
    head: str | None = None
    latest_label: datetime | None = None
    totals: Counter[str] | None = None

    def __post_init__(self) -> None:
        if self.totals is None:
            self.totals = Counter()


@dataclass
class _ResponseState:
    scope: str
    count: int = 0
    head: str | None = None
    latest_label: datetime | None = None
    pitch: dict[str, list[int]] | None = None
    velocity: dict[str, list[int]] | None = None
    missing_timestamp: bool = False
    missing_metadata: bool = False

    def __post_init__(self) -> None:
        if self.pitch is None:
            self.pitch = {}
        if self.velocity is None:
            self.velocity = {}


def build_training_rows(games: Iterable[NormalizedHistoricalGame], *, regular_season_only: bool = False) -> TrainingDataset:
    """Build compact rows in official first-pitch order with prior-only accumulators."""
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

    source_sets: dict[str, SourceHashSet] = {}
    evidence_nodes: dict[str, EvidenceNode] = {}
    response_nodes: dict[str, ResponseEvidenceNode] = {}
    aggregates: dict[str, _AggregateState] = {}
    responses: dict[str, _ResponseState] = {}
    pending: list[tuple[datetime, str, NormalizedHistoricalGame]] = []

    def source_set(hashes: tuple[str, ...]) -> str:
        values = _hashes(hashes, "ledger source hashes")
        digest = canonical_json_hash(list(values))
        source_sets.setdefault(digest, SourceHashSet(digest, values))
        return digest

    def aggregate(scope: str) -> _AggregateState:
        return aggregates.setdefault(scope, _AggregateState(scope))

    def append_aggregate(scope: str, game: NormalizedHistoricalGame, values: Mapping[str, int]) -> None:
        state = aggregate(scope)
        count = state.count + 1
        data = {
            "previous_hash": state.head, "scope": scope, "count": count,
            "game_id": game.game_id, "label_available_at": game.label_available_at.isoformat(),
            "source_set_hash": source_set(game.source_hashes),
        }
        node_hash = canonical_json_hash(data)
        evidence_nodes[node_hash] = EvidenceNode(
            node_hash, state.head, scope, count, game.game_id,
            game.label_available_at, data["source_set_hash"],
        )
        state.count = count
        state.head = node_hash
        state.latest_label = game.label_available_at
        assert state.totals is not None
        state.totals.update(values)

    def append_response(game: NormalizedHistoricalGame, event: NormalizedPitchEvent) -> None:
        if event.result not in _OPPORTUNITIES:
            return
        if event.game_id != game.game_id:
            raise TrainingDataError("pitch response event parent game is inconsistent")
        if event.event_at is not None and event.event_at > game.label_available_at:
            return
        scope = f"response:{event.batting_team_id}"
        state = responses.setdefault(scope, _ResponseState(scope))
        count = state.count + 1
        event_hash = canonical_json_hash(event.canonical_data())
        data = {
            "previous_hash": state.head, "scope": scope, "count": count,
            "game_id": game.game_id, "source_event_id": event.source_event_id,
            "label_available_at": game.label_available_at.isoformat(),
            "event_at": None if event.event_at is None else event.event_at.isoformat(),
            "event_hash": event_hash, "source_set_hash": source_set(event.source_hashes),
            "pitch_type": event.pitch_type, "velocity_band": event.velocity_band, "result": event.result,
        }
        node_hash = canonical_json_hash(data)
        if node_hash in response_nodes:
            raise TrainingDataError("duplicate pitch response evidence node")
        response_nodes[node_hash] = ResponseEvidenceNode(
            node_hash, state.head, scope, count, game.game_id, event.source_event_id,
            game.label_available_at, event.event_at, event_hash, data["source_set_hash"],
            event.pitch_type, event.velocity_band, event.result,
        )
        state.count = count
        state.head = node_hash
        state.latest_label = game.label_available_at
        if event.event_at is None:
            state.missing_timestamp = True
            return
        if event.pitch_type is None or event.velocity_band is None:
            state.missing_metadata = True
            return
        hit = int(event.result in _HITS)
        assert state.pitch is not None and state.velocity is not None
        for target, label in ((state.pitch, event.pitch_type), (state.velocity, event.velocity_band)):
            target.setdefault(label, [0, 0])
            target[label][0] += 1
            target[label][1] += hit

    def activate(game: NormalizedHistoricalGame) -> None:
        for pitcher in game.pitchers:
            if pitcher.starter:
                append_aggregate(f"starter:{pitcher.source_player_id}", game, {
                    "outs": pitcher.outs, "batters_faced": pitcher.batters_faced,
                    "hits": pitcher.hits, "walks_hbp": pitcher.walks_hbp,
                    "home_runs": pitcher.home_runs, "strikeouts": pitcher.strikeouts,
                    "runs": pitcher.runs,
                })
            else:
                append_aggregate(f"reliever:{pitcher.source_player_id}", game, {
                    "outs": pitcher.outs, "runs": pitcher.runs,
                    "inherited_runners": pitcher.inherited_runners or 0,
                })
        for segment in game.team_segments:
            append_aggregate(f"team:{segment.team_id}:{segment.segment_id}", game, {
                "traffic": segment.traffic, "runs": segment.runs,
            })
        for bullpen in game.bullpens:
            append_aggregate(f"bullpen:{bullpen.team_id}", game, {
                "outs": bullpen.outs, "runs": bullpen.runs,
            })
        # Response features are regular-season evidence even when callers retain nonregular rows.
        if game.regular_season:
            for event in sorted(
                game.pitch_events,
                key=lambda item: (item.event_at or datetime.max.replace(tzinfo=KST), item.source_event_id),
            ):
                append_response(game, event)

    def evidence_ref(scope: str) -> tuple[EvidenceReference, _AggregateState]:
        state = aggregate(scope)
        return EvidenceReference(state.head, state.count), state

    def response_feature(team_id: str) -> tuple[
        tuple[ResponseFeature, ...], tuple[ResponseFeature, ...], str, str | None,
        ResponseEvidenceReference, int, datetime | None,
    ]:
        state = responses.get(f"response:{team_id}")
        if state is None:
            return (), (), "unavailable", "no_prior_relay_pitch_events", ResponseEvidenceReference(None, 0), 0, None
        reference = ResponseEvidenceReference(state.head, state.count)
        if state.missing_timestamp:
            return (), (), "unavailable", "relay_pitch_timestamp_missing", reference, state.count, state.latest_label
        if state.missing_metadata:
            return (), (), "unavailable", "relay_pitch_metadata_missing", reference, state.count, state.latest_label
        assert state.pitch is not None and state.velocity is not None
        pitch = tuple(ResponseFeature(label, value[0], value[1] / value[0]) for label, value in sorted(state.pitch.items()))
        velocity = tuple(ResponseFeature(label, value[0], value[1] / value[0]) for label, value in sorted(state.velocity.items()))
        return pitch, velocity, "available", None, reference, state.count, state.latest_label

    starters: list[StarterAppearanceRow] = []
    teams: list[TeamGameSegmentRow] = []
    relievers: list[RelieverAppearanceRow] = []
    bullpens: list[BullpenSegmentRow] = []
    for game in eligible:
        while pending and pending[0][0] < game.scheduled_first_pitch:
            _, _, prior_game = heapq.heappop(pending)
            activate(prior_game)
        baseline = datetime(game.game_date.year, 1, 1, tzinfo=KST)
        for pitcher in game.pitchers:
            scope = f"{'starter' if pitcher.starter else 'reliever'}:{pitcher.source_player_id}"
            evidence, state = evidence_ref(scope)
            totals = state.totals or Counter()
            feature_as_of = state.latest_label or baseline
            player_id = f"naver-player:{pitcher.source_player_id}"
            common = dict(
                schema_version=SCHEMA_VERSION, game_id=game.game_id, team_id=pitcher.team_id,
                player_id=player_id, source_player_id=pitcher.source_player_id,
                id_mapping_contract=ID_MAPPING_CONTRACT, game_date=game.game_date,
                scheduled_first_pitch=game.scheduled_first_pitch, feature_as_of=feature_as_of,
                label_available_at=game.label_available_at, source_hashes=game.source_hashes,
                feature_schema_hash=FEATURE_SCHEMA_HASH, regular_season=game.regular_season,
                completion_status=game.completion_status,
                label_availability_policy=game.label_availability_policy,
                label_availability_quality=game.label_availability_quality,
            )
            if pitcher.starter:
                feature = StarterFeatures(
                    state.count, totals["outs"], totals["batters_faced"], totals["hits"],
                    totals["walks_hbp"], totals["home_runs"], totals["strikeouts"], totals["runs"], evidence,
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
                    state.count, totals["outs"], totals["runs"], totals["inherited_runners"], evidence,
                )
                relievers.append(RelieverAppearanceRow(
                    row_family="reliever-appearance", natural_key=f"{game.game_id}:reliever:{player_id}",
                    segment_id=f"reliever:{player_id}", features=feature,
                    labels=RelieverLabels(
                        pitcher.role, pitcher.tier_evidence, pitcher.entry_inning,
                        pitcher.pitches, pitcher.inherited_runners, pitcher.runs,
                    ), **common,
                ))

        for segment in game.team_segments:
            evidence, state = evidence_ref(f"team:{segment.team_id}:{segment.segment_id}")
            totals = state.totals or Counter()
            pitch, velocity, quality, reason, response_evidence, event_count, response_time = response_feature(segment.team_id)
            feature_as_of = max((value for value in (state.latest_label, response_time) if value is not None), default=baseline)
            feature = TeamGameFeatures(
                state.count, totals["traffic"], totals["runs"], evidence,
                pitch, velocity, quality, reason, response_evidence, event_count,
            )
            common = dict(
                schema_version=SCHEMA_VERSION, row_family="team-game-segment",
                natural_key=f"{game.game_id}:team:{segment.team_id}:{segment.segment_id}",
                game_id=game.game_id, team_id=segment.team_id, player_id=None,
                source_player_id=None, segment_id=segment.segment_id,
                id_mapping_contract=ID_MAPPING_CONTRACT, game_date=game.game_date,
                scheduled_first_pitch=game.scheduled_first_pitch, feature_as_of=feature_as_of,
                label_available_at=game.label_available_at, source_hashes=game.source_hashes,
                feature_schema_hash=FEATURE_SCHEMA_HASH, regular_season=game.regular_season,
                completion_status=game.completion_status,
                label_availability_policy=game.label_availability_policy,
                label_availability_quality=game.label_availability_quality,
            )
            teams.append(TeamGameSegmentRow(
                features=feature,
                labels=TeamGameLabels(
                    segment.traffic, segment.hits, segment.walks, segment.hit_by_pitch,
                    segment.extra_base_hits, segment.home_runs, segment.gdp, segment.lob,
                    segment.runs, segment.re_observations,
                ),
                **common,
            ))

        for bullpen in game.bullpens:
            evidence, state = evidence_ref(f"bullpen:{bullpen.team_id}")
            totals = state.totals or Counter()
            feature_as_of = state.latest_label or baseline
            bullpens.append(BullpenSegmentRow(
                SCHEMA_VERSION, "bullpen-segment", f"{game.game_id}:bullpen:{bullpen.team_id}:innings-5-9",
                game.game_id, bullpen.team_id, None, None, "innings-5-9", ID_MAPPING_CONTRACT,
                game.game_date, game.scheduled_first_pitch, feature_as_of, game.label_available_at,
                game.source_hashes, FEATURE_SCHEMA_HASH, game.regular_season, game.completion_status,
                BullpenFeatures(state.count, totals["outs"], totals["runs"], evidence),
                BullpenLabels(bullpen.outs, bullpen.outs / 3.0, bullpen.role_mixture, bullpen.runs, bullpen.leverage_band),
                game.label_availability_policy, game.label_availability_quality,
            ))
        heapq.heappush(pending, (game.label_available_at, game.game_id, game))

    dataset = _dataset_from_rows(
        (*starters, *teams, *relievers, *bullpens),
        source_hash_ledger=tuple(source_sets.values()),
        evidence_ledger=tuple(evidence_nodes.values()),
        response_evidence_ledger=tuple(response_nodes.values()),
    )
    return TrainingDataset(
        dataset.starter_appearances, dataset.team_game_segments, dataset.reliever_appearances,
        dataset.bullpen_segments, dataset.training_hash, tuple(sorted(exclusions.items())), None,
        dataset.source_hash_ledger, dataset.evidence_ledger, dataset.response_evidence_ledger,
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
        _bounded_text(row.label_availability_policy, "label availability policy")
        _choice(
            row.label_availability_quality,
            "label availability quality",
            {"provided", "inferred_next_day_0600", "quarantined_ambiguous_relay_timing"},
        )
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
        _validate_prior_evidence(row)
    return result


def _validate_prior_evidence(row: TrainingRow) -> EvidenceReference:
    prior = row.features.prior_evidence
    if type(prior) is not EvidenceReference:
        raise TrainingDataError("prior_evidence must be a strict content-addressed reference")
    _bounded_int(prior.count, "prior evidence count", 0, MAX_ROWS)
    if prior.count == 0:
        if prior.head is not None:
            raise TrainingDataError("empty prior evidence must not have a chain head")
    elif type(prior.head) is not str or not _SHA256.fullmatch(prior.head):
        raise TrainingDataError("nonempty prior evidence requires a SHA-256 chain head")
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
    response_reference = features.pitch_response_evidence
    if type(response_reference) is not ResponseEvidenceReference:
        raise TrainingDataError("pitch response evidence must be a strict content-addressed reference")
    _bounded_int(response_reference.count, "pitch response evidence count", 0, MAX_ROWS)
    if response_reference.count == 0:
        if response_reference.head is not None:
            raise TrainingDataError("empty pitch response evidence must not have a chain head")
    elif type(response_reference.head) is not str or not _SHA256.fullmatch(response_reference.head):
        raise TrainingDataError("pitch response evidence requires a SHA-256 chain head")
    if features.pitch_response_event_count != response_reference.count:
        raise TrainingDataError("pitch response event count must match evidence count")
    if features.pitch_response_quality == "available":
        if features.pitch_response_unavailable_reason is not None or not features.pitch_responses or not features.velocity_responses:
            raise TrainingDataError("available pitch response structure is incoherent")
        if features.pitch_response_event_count <= 0:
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
            if features.pitch_response_event_count or response_reference:
                raise TrainingDataError("no-prior pitch response evidence must be empty")
        elif features.pitch_response_event_count <= 0 or not response_reference:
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


def _pruned_ledgers(
    dataset: TrainingDataset, rows: Sequence[TrainingRow],
) -> tuple[tuple[SourceHashSet, ...], tuple[EvidenceNode, ...], tuple[ResponseEvidenceNode, ...]]:
    evidence_map = {item.node_hash: item for item in dataset.evidence_ledger}
    response_map = {item.node_hash: item for item in dataset.response_evidence_ledger}
    evidence_hashes: set[str] = set()
    response_hashes: set[str] = set()
    source_set_hashes: set[str] = set()

    def collect(head: str | None, nodes: Mapping[str, Any], selected: set[str]) -> None:
        current = head
        while current is not None:
            if current in selected:
                return
            node = nodes.get(current)
            if node is None:
                raise TrainingDataError("selected row references unresolved provenance")
            selected.add(current)
            source_set_hashes.add(node.source_set_hash)
            current = node.previous_hash

    for row in rows:
        collect(row.features.prior_evidence.head, evidence_map, evidence_hashes)
        if type(row) is TeamGameSegmentRow:
            collect(row.features.pitch_response_evidence.head, response_map, response_hashes)
    source_ledger = tuple(
        item for item in dataset.source_hash_ledger if item.set_hash in source_set_hashes
    )
    evidence_ledger = tuple(
        item for item in dataset.evidence_ledger if item.node_hash in evidence_hashes
    )
    response_ledger = tuple(
        item for item in dataset.response_evidence_ledger if item.node_hash in response_hashes
    )
    return source_ledger, evidence_ledger, response_ledger


def _dataset_from_rows(
    rows: Iterable[TrainingRow],
    *,
    validate: bool = True,
    source_hash_ledger: Iterable[SourceHashSet] = (),
    evidence_ledger: Iterable[EvidenceNode] = (),
    response_evidence_ledger: Iterable[ResponseEvidenceNode] = (),
) -> TrainingDataset:
    values = tuple(rows)
    if validate:
        validate_training_rows(values)
    starters = tuple(sorted((row for row in values if type(row) is StarterAppearanceRow), key=lambda row: row.natural_key))
    teams = tuple(sorted((row for row in values if type(row) is TeamGameSegmentRow), key=lambda row: row.natural_key))
    relievers = tuple(sorted((row for row in values if type(row) is RelieverAppearanceRow), key=lambda row: row.natural_key))
    bullpens = tuple(sorted((row for row in values if type(row) is BullpenSegmentRow), key=lambda row: row.natural_key))
    source_sets = tuple(sorted(source_hash_ledger, key=lambda item: item.set_hash))
    evidence_nodes = tuple(sorted(evidence_ledger, key=lambda item: item.node_hash))
    response_nodes = tuple(sorted(response_evidence_ledger, key=lambda item: item.node_hash))
    if validate:
        _validate_ledgers((*starters, *teams, *relievers, *bullpens), source_sets, evidence_nodes, response_nodes)
    training_hash = _incremental_training_hash(
        (*starters, *teams, *relievers, *bullpens), source_sets, evidence_nodes, response_nodes,
    )
    return TrainingDataset(
        starters, teams, relievers, bullpens, training_hash, (), None,
        source_sets, evidence_nodes, response_nodes,
    )


def _incremental_training_hash(
    rows: Iterable[TrainingRow],
    source_sets: Iterable[SourceHashSet],
    evidence_nodes: Iterable[EvidenceNode],
    response_nodes: Iterable[ResponseEvidenceNode],
) -> str:
    digest = hashlib.sha256()
    digest.update(b"model-v2-canonical-training-v3\n")
    for section, values in (
        ("rows", rows),
        ("source_hash_ledger", source_sets),
        ("evidence_ledger", evidence_nodes),
        ("response_evidence_ledger", response_nodes),
    ):
        digest.update(section.encode("ascii") + b"\n")
        for value in values:
            digest.update(_canonical_bytes(_jsonable(value)) + b"\n")
    return "sha256:" + digest.hexdigest()


def _row_evidence_scope(row: TrainingRow) -> str:
    if type(row) is StarterAppearanceRow:
        return f"starter:{row.source_player_id}"
    if type(row) is RelieverAppearanceRow:
        return f"reliever:{row.source_player_id}"
    if type(row) is TeamGameSegmentRow:
        return f"team:{row.team_id}:{row.segment_id}"
    return f"bullpen:{row.team_id}"


def _validate_ledgers(
    rows: Sequence[TrainingRow],
    source_sets: tuple[SourceHashSet, ...],
    evidence_nodes: tuple[EvidenceNode, ...],
    response_nodes: tuple[ResponseEvidenceNode, ...],
) -> None:
    if len(source_sets) > MAX_ROWS or len(evidence_nodes) > MAX_ROWS or len(response_nodes) > MAX_ROWS * 10:
        raise TrainingDataError("training provenance ledger exceeds maximum")
    source_map: dict[str, SourceHashSet] = {}
    for item in source_sets:
        if type(item) is not SourceHashSet or item.set_hash in source_map:
            raise TrainingDataError("source hash ledger entries must be strict and unique")
        hashes = _hashes(item.source_hashes, "source hash ledger values")
        if item.set_hash != canonical_json_hash(list(hashes)):
            raise TrainingDataError("source hash ledger digest mismatch")
        source_map[item.set_hash] = item
    evidence_map: dict[str, EvidenceNode] = {}
    for item in evidence_nodes:
        if type(item) is not EvidenceNode or item.node_hash in evidence_map:
            raise TrainingDataError("prior evidence ledger entries must be strict and unique")
        _safe_id(item.scope, "prior evidence scope")
        _bounded_int(item.count, "prior evidence node count", 1, MAX_ROWS)
        _game_id(item.game_id)
        _aware_kst(item.label_available_at, "prior evidence label availability")
        if item.source_set_hash not in source_map:
            raise TrainingDataError("prior evidence source set is unresolved")
        expected = canonical_json_hash({
            "previous_hash": item.previous_hash, "scope": item.scope, "count": item.count,
            "game_id": item.game_id, "label_available_at": item.label_available_at.isoformat(),
            "source_set_hash": item.source_set_hash,
        })
        if item.node_hash != expected:
            raise TrainingDataError("prior evidence node digest mismatch")
        evidence_map[item.node_hash] = item
    for item in evidence_nodes:
        previous = evidence_map.get(item.previous_hash) if item.previous_hash is not None else None
        if (item.count == 1) != (previous is None):
            raise TrainingDataError("prior evidence chain origin is invalid")
        if previous is not None and (previous.scope != item.scope or previous.count + 1 != item.count):
            raise TrainingDataError("prior evidence chain linkage is invalid")

    response_map: dict[str, ResponseEvidenceNode] = {}
    event_hashes: set[str] = set()
    for item in response_nodes:
        if type(item) is not ResponseEvidenceNode or item.node_hash in response_map:
            raise TrainingDataError("response evidence ledger entries must be strict and unique")
        _safe_id(item.scope, "response evidence scope")
        _bounded_int(item.count, "response evidence node count", 1, MAX_ROWS * 10)
        _game_id(item.game_id)
        _safe_id(item.source_event_id, "response source event ID")
        _aware_kst(item.label_available_at, "response label availability")
        if item.event_at is not None:
            _aware_kst(item.event_at, "response event timestamp")
            if item.event_at > item.label_available_at:
                raise TrainingDataError("response event follows parent label availability")
        if type(item.event_hash) is not str or not _SHA256.fullmatch(item.event_hash) or item.event_hash in event_hashes:
            raise TrainingDataError("response event hashes must be unique SHA-256 values")
        event_hashes.add(item.event_hash)
        if item.source_set_hash not in source_map:
            raise TrainingDataError("response evidence source set is unresolved")
        expected = canonical_json_hash({
            "previous_hash": item.previous_hash, "scope": item.scope, "count": item.count,
            "game_id": item.game_id, "source_event_id": item.source_event_id,
            "label_available_at": item.label_available_at.isoformat(),
            "event_at": None if item.event_at is None else item.event_at.isoformat(),
            "event_hash": item.event_hash, "source_set_hash": item.source_set_hash,
            "pitch_type": item.pitch_type, "velocity_band": item.velocity_band, "result": item.result,
        })
        if item.node_hash != expected:
            raise TrainingDataError("response evidence node digest mismatch")
        response_map[item.node_hash] = item
    for item in response_nodes:
        previous = response_map.get(item.previous_hash) if item.previous_hash is not None else None
        if (item.count == 1) != (previous is None):
            raise TrainingDataError("response evidence chain origin is invalid")
        if previous is not None and (previous.scope != item.scope or previous.count + 1 != item.count):
            raise TrainingDataError("response evidence chain linkage is invalid")

    for row in rows:
        reference = row.features.prior_evidence
        node = evidence_map.get(reference.head) if reference.head is not None else None
        if reference.count == 0:
            if node is not None:
                raise TrainingDataError("empty prior evidence unexpectedly resolves")
        elif node is None or node.count != reference.count or node.scope != _row_evidence_scope(row):
            raise TrainingDataError("row prior evidence reference is unresolved or mismatched")
        if node is not None:
            if node.label_available_at >= row.scheduled_first_pitch:
                raise TrainingDataError("feature source label availability must be strictly before first pitch")
            if row.feature_as_of < node.label_available_at:
                raise TrainingDataError("feature_as_of cannot precede prior evidence")
        if type(row) is TeamGameSegmentRow:
            response_reference = row.features.pitch_response_evidence
            response_node = response_map.get(response_reference.head) if response_reference.head is not None else None
            if response_reference.count == 0:
                if response_node is not None:
                    raise TrainingDataError("empty response evidence unexpectedly resolves")
            elif (
                response_node is None
                or response_node.count != response_reference.count
                or response_node.scope != f"response:{row.team_id}"
            ):
                raise TrainingDataError("row response evidence reference is unresolved or mismatched")
            if response_node is not None:
                if response_node.label_available_at >= row.scheduled_first_pitch:
                    raise TrainingDataError("response source label availability must be strictly before first pitch")
                if row.feature_as_of < response_node.label_available_at:
                    raise TrainingDataError("feature_as_of cannot precede response evidence")


# The logical row schema remains 2.0; publication v3 describes compact
# content-addressed ledgers and structured physical storage.
_FAMILY_FILES = MappingProxyType({
    "starter-appearance": "starter-appearance-v3.parquet",
    "team-game-segment": "team-game-segment-v3.parquet",
    "reliever-appearance": "reliever-appearance-v3.parquet",
    "bullpen-segment": "bullpen-segment-v3.parquet",
})
_LEDGER_FILES = MappingProxyType({
    "source_hash_ledger": "source-hash-ledger-v3.parquet",
    "evidence_ledger": "evidence-ledger-v3.parquet",
    "response_evidence_ledger": "response-evidence-ledger-v3.parquet",
})
TRAINING_GENERATION_FILES = tuple(sorted({
    *_FAMILY_FILES.values(), *_LEDGER_FILES.values(),
}))
_MANIFEST = "training-manifest-v3.json"
_CURRENT = "CURRENT"
_PARQUET_PROVENANCE_KEY = b"model_v2.provenance"
_PARQUET_WRITER = MappingProxyType({
    "pyarrow_version": pa.__version__,
    "format_version": "2.6",
    "compression": "zstd",
    "use_dictionary": False,
    "write_statistics": False,
    "data_page_version": "1.0",
})


def _parquet_writer_identity(batch_rows: int | None = None) -> dict[str, Any]:
    return {**dict(_PARQUET_WRITER), "batch_rows": PARQUET_BATCH_ROWS if batch_rows is None else batch_rows}


def _struct(fields_: list[tuple[str, pa.DataType, bool]]) -> pa.StructType:
    return pa.struct([pa.field(name, kind, nullable=nullable) for name, kind, nullable in fields_])


def _list_arrow(kind: pa.DataType) -> pa.ListType:
    return pa.list_(pa.field("element", kind))


_HASH_LIST = _list_arrow(pa.string())
_EVIDENCE_REF_ARROW = _struct([("head", pa.string(), True), ("count", pa.int64(), False)])
_RESPONSE_ARROW = _struct([
    ("label", pa.string(), False), ("opportunities", pa.int64(), False), ("avg", pa.float64(), False),
])
_RE_OBSERVATION_ARROW = _struct([
    ("outs", pa.int64(), False), ("base_mask", pa.int64(), False),
    ("runs_to_end", pa.int64(), False), ("source_hashes", _HASH_LIST, False),
])
_ROLE_ARROW = _struct([("role", pa.string(), False), ("count", pa.int64(), False)])
_COMMON_ARROW_FIELDS = [
    pa.field("schema_version", pa.string(), nullable=False),
    pa.field("row_family", pa.string(), nullable=False),
    pa.field("natural_key", pa.string(), nullable=False),
    pa.field("game_id", pa.string(), nullable=False),
    pa.field("team_id", pa.string(), nullable=False),
    pa.field("player_id", pa.string(), nullable=True),
    pa.field("source_player_id", pa.string(), nullable=True),
    pa.field("segment_id", pa.string(), nullable=False),
    pa.field("id_mapping_contract", pa.string(), nullable=False),
    pa.field("game_date", pa.date32(), nullable=False),
    pa.field("scheduled_first_pitch", pa.timestamp("us", tz="Asia/Seoul"), nullable=False),
    pa.field("feature_as_of", pa.timestamp("us", tz="Asia/Seoul"), nullable=False),
    pa.field("label_available_at", pa.timestamp("us", tz="Asia/Seoul"), nullable=False),
    pa.field("source_hashes", _HASH_LIST, nullable=False),
    pa.field("feature_schema_hash", pa.string(), nullable=False),
    pa.field("regular_season", pa.bool_(), nullable=False),
    pa.field("completion_status", pa.string(), nullable=False),
    pa.field("label_availability_policy", pa.string(), nullable=False),
    pa.field("label_availability_quality", pa.string(), nullable=False),
]


def _row_arrow_schemas() -> dict[str, pa.Schema]:
    return {
        "starter-appearance": pa.schema([*_COMMON_ARROW_FIELDS,
            pa.field("features", _struct([
                ("prior_appearances", pa.int64(), False), ("prior_outs", pa.int64(), False),
                ("prior_batters_faced", pa.int64(), False), ("prior_hits", pa.int64(), False),
                ("prior_walks_hbp", pa.int64(), False), ("prior_home_runs", pa.int64(), False),
                ("prior_strikeouts", pa.int64(), False), ("prior_runs", pa.int64(), False),
                ("prior_evidence", _EVIDENCE_REF_ARROW, False),
            ]), nullable=False),
            pa.field("labels", _struct([
                ("outs", pa.int64(), False), ("batters_faced", pa.int64(), False),
                ("hits", pa.int64(), False), ("walks", pa.int64(), False),
                ("hit_by_pitch", pa.int64(), False), ("walks_hbp", pa.int64(), False),
                ("home_runs", pa.int64(), False), ("strikeouts", pa.int64(), False),
                ("runs", pa.int64(), False), ("exit_before_4", pa.bool_(), False),
                ("exit_before_5", pa.bool_(), False), ("exit_before_6", pa.bool_(), False),
            ]), nullable=False),
        ]),
        "team-game-segment": pa.schema([*_COMMON_ARROW_FIELDS,
            pa.field("features", _struct([
                ("prior_games", pa.int64(), False), ("prior_traffic", pa.int64(), False),
                ("prior_runs", pa.int64(), False), ("prior_evidence", _EVIDENCE_REF_ARROW, False),
                ("pitch_responses", _list_arrow(_RESPONSE_ARROW), False),
                ("velocity_responses", _list_arrow(_RESPONSE_ARROW), False),
                ("pitch_response_quality", pa.string(), False),
                ("pitch_response_unavailable_reason", pa.string(), True),
                ("pitch_response_evidence", _EVIDENCE_REF_ARROW, False),
                ("pitch_response_event_count", pa.int64(), False),
            ]), nullable=False),
            pa.field("labels", _struct([
                ("traffic", pa.int64(), False), ("hits", pa.int64(), False),
                ("walks", pa.int64(), False), ("hit_by_pitch", pa.int64(), False),
                ("extra_base_hits", pa.int64(), False), ("home_runs", pa.int64(), False),
                ("gdp", pa.int64(), False), ("lob", pa.int64(), False),
                ("runs", pa.int64(), False), ("re_observations", _list_arrow(_RE_OBSERVATION_ARROW), False),
            ]), nullable=False),
        ]),
        "reliever-appearance": pa.schema([*_COMMON_ARROW_FIELDS,
            pa.field("features", _struct([
                ("prior_appearances", pa.int64(), False), ("prior_outs", pa.int64(), False),
                ("prior_runs", pa.int64(), False), ("prior_inherited_runners", pa.int64(), False),
                ("prior_evidence", _EVIDENCE_REF_ARROW, False),
            ]), nullable=False),
            pa.field("labels", _struct([
                ("role", pa.string(), False), ("tier_evidence", _list_arrow(pa.string()), False),
                ("entry_inning", pa.int64(), False), ("pitches", pa.int64(), False),
                ("inherited_runners", pa.int64(), False), ("runs", pa.int64(), False),
            ]), nullable=False),
        ]),
        "bullpen-segment": pa.schema([*_COMMON_ARROW_FIELDS,
            pa.field("features", _struct([
                ("prior_segments", pa.int64(), False), ("prior_outs", pa.int64(), False),
                ("prior_runs", pa.int64(), False), ("prior_evidence", _EVIDENCE_REF_ARROW, False),
            ]), nullable=False),
            pa.field("labels", _struct([
                ("outs", pa.int64(), False), ("innings", pa.float64(), False),
                ("role_mixture", _list_arrow(_ROLE_ARROW), False), ("runs", pa.int64(), False),
                ("leverage_band", pa.string(), False),
            ]), nullable=False),
        ]),
    }


def _ledger_arrow_schemas() -> dict[str, pa.Schema]:
    return {
        "source_hash_ledger": pa.schema([
            pa.field("set_hash", pa.string(), nullable=False),
            pa.field("source_hashes", _HASH_LIST, nullable=False),
        ]),
        "evidence_ledger": pa.schema([
            pa.field("node_hash", pa.string(), nullable=False),
            pa.field("previous_hash", pa.string(), nullable=True),
            pa.field("scope", pa.string(), nullable=False),
            pa.field("count", pa.int64(), nullable=False),
            pa.field("game_id", pa.string(), nullable=False),
            pa.field("label_available_at", pa.timestamp("us", tz="Asia/Seoul"), nullable=False),
            pa.field("source_set_hash", pa.string(), nullable=False),
        ]),
        "response_evidence_ledger": pa.schema([
            pa.field("node_hash", pa.string(), nullable=False),
            pa.field("previous_hash", pa.string(), nullable=True),
            pa.field("scope", pa.string(), nullable=False),
            pa.field("count", pa.int64(), nullable=False),
            pa.field("game_id", pa.string(), nullable=False),
            pa.field("source_event_id", pa.string(), nullable=False),
            pa.field("label_available_at", pa.timestamp("us", tz="Asia/Seoul"), nullable=False),
            pa.field("event_at", pa.timestamp("us", tz="Asia/Seoul"), nullable=True),
            pa.field("event_hash", pa.string(), nullable=False),
            pa.field("source_set_hash", pa.string(), nullable=False),
            pa.field("pitch_type", pa.string(), nullable=True),
            pa.field("velocity_band", pa.string(), nullable=True),
            pa.field("result", pa.string(), nullable=False),
        ]),
    }


def _logical_schema_hash() -> str:
    types = (
        StarterAppearanceRow, TeamGameSegmentRow, RelieverAppearanceRow, BullpenSegmentRow,
        SourceHashSet, EvidenceNode, ResponseEvidenceNode,
    )
    return canonical_json_hash({
        "version": TRAINING_LOGICAL_SCHEMA_VERSION,
        "types": {
            kind.__name__: [(field.name, str(field.type)) for field in fields(kind)]
            for kind in types
        },
    })


LOGICAL_SCHEMA_HASH = _logical_schema_hash()


def _arrow_value(value: Any, *, field_name: str | None = None) -> Any:
    if is_dataclass(value):
        return {field.name: _arrow_value(getattr(value, field.name), field_name=field.name) for field in fields(value)}
    if isinstance(value, tuple):
        if field_name == "role_mixture":
            return [{"role": item[0], "count": item[1]} for item in value]
        return [_arrow_value(item) for item in value]
    return value


def _arrow_row_to_json(value: Mapping[str, Any]) -> dict[str, Any]:
    result = dict(value)
    result["game_date"] = result["game_date"].isoformat()
    for name in ("scheduled_first_pitch", "feature_as_of", "label_available_at"):
        result[name] = result[name].isoformat()
    labels = dict(result["labels"])
    if "role_mixture" in labels:
        labels["role_mixture"] = [[item["role"], item["count"]] for item in labels["role_mixture"]]
    result["labels"] = labels
    return result


def _schema_digest(schema: pa.Schema) -> str:
    return "sha256:" + hashlib.sha256(schema.serialize().to_pybytes()).hexdigest()


def _schema_maps(
    provenance: Mapping[str, Any], *, writer_identity: Mapping[str, Any] | None = None,
) -> tuple[dict[str, pa.Schema], dict[str, str], str]:
    base = {**_row_arrow_schemas(), **_ledger_arrow_schemas()}
    metadata = {_PARQUET_PROVENANCE_KEY: _canonical_bytes(provenance)}
    schemas = {name: schema.with_metadata(metadata) for name, schema in base.items()}
    digests = {name: _schema_digest(schema) for name, schema in schemas.items()}
    physical = canonical_json_hash({
        "schemas": dict(sorted(digests.items())),
        "writer": dict(writer_identity or _parquet_writer_identity()),
    })
    return schemas, digests, physical


def _write_parquet_descriptor(descriptor: int, values: Sequence[Any], schema: pa.Schema) -> int:
    handle = os.fdopen(os.dup(descriptor), "wb")
    writer = pq.ParquetWriter(
        handle, schema, version=_PARQUET_WRITER["format_version"],
        compression=_PARQUET_WRITER["compression"],
        use_dictionary=_PARQUET_WRITER["use_dictionary"],
        write_statistics=_PARQUET_WRITER["write_statistics"],
        data_page_version=_PARQUET_WRITER["data_page_version"],
    )
    try:
        if not values:
            writer.write_table(pa.Table.from_pylist([], schema=schema))
        for start in range(0, len(values), PARQUET_BATCH_ROWS):
            batch_values = [_arrow_value(item) for item in values[start:start + PARQUET_BATCH_ROWS]]
            writer.write_table(
                pa.Table.from_pylist(batch_values, schema=schema),
                row_group_size=PARQUET_BATCH_ROWS,
            )
    finally:
        writer.close()
        if not handle.closed:
            handle.close()
    os.fsync(descriptor)
    with os.fdopen(os.dup(descriptor), "rb") as source:
        return pq.ParquetFile(source).num_row_groups


def write_parquet_descriptor(
    descriptor: int,
    values: Sequence[Any],
    schema: pa.Schema,
) -> int:
    """Write one bounded deterministic Parquet file to an already-secured descriptor."""
    return _write_parquet_descriptor(descriptor, values, schema)


def _pointer_data(generation_id: str, manifest_hash: str) -> bytes:
    return _canonical_bytes({"generation_id": generation_id, "manifest_hash": manifest_hash}) + b"\n"


def _publish_current_pointer(
    root_handle: RootHandle,
    generation_id: str,
    manifest_hash: str,
) -> None:
    root_fd = root_handle.root_fd
    descriptor = None
    temporary = f".CURRENT-{os.getpid()}-{time.time_ns()}"
    try:
        _publication_root_hook("before", root_handle)
        _verify_root_handle(root_handle)
        try:
            existing_fd = _open_secure_regular_at(root_fd, _CURRENT)
        except FileNotFoundError:
            existing_fd = None
        if existing_fd is not None:
            try:
                existing_bytes = _read_open_descriptor(existing_fd, MAX_HISTORY_BYTES)
                existing = _json_from_bytes(existing_bytes, "training CURRENT")
                _verify_open_entry(root_fd, _CURRENT, existing_fd)
            finally:
                os.close(existing_fd)
            if existing_bytes != _pointer_data(generation_id, manifest_hash) or existing != {
                "generation_id": generation_id, "manifest_hash": manifest_hash,
            }:
                raise TrainingDataError("conflicting existing training CURRENT pointer")
            _publication_root_hook("after", root_handle)
            _verify_root_handle(root_handle)
            return
        descriptor = _open_secure_regular_at(
            root_fd, temporary, write=True, create_exclusive=True,
        )
        data = _pointer_data(generation_id, manifest_hash)
        if os.write(descriptor, data) != len(data):
            raise TrainingDataError("training CURRENT short write")
        os.fsync(descriptor)
        os.close(descriptor)
        descriptor = None
        try:
            os.link(
                temporary, _CURRENT, src_dir_fd=root_fd, dst_dir_fd=root_fd,
                follow_symlinks=False,
            )
        except FileExistsError:
            existing_fd = _open_secure_regular_at(root_fd, _CURRENT)
            try:
                existing_bytes = _read_open_descriptor(existing_fd, MAX_HISTORY_BYTES)
                _verify_open_entry(root_fd, _CURRENT, existing_fd)
            finally:
                os.close(existing_fd)
            if existing_bytes != data:
                raise TrainingDataError("conflicting existing training CURRENT pointer")
        os.unlink(temporary, dir_fd=root_fd)
        os.fsync(root_fd)
        _publication_root_hook("after", root_handle)
        _verify_root_handle(root_handle)
    except TrainingStoreError as error:
        raise TrainingDataError(str(error)) from error
    finally:
        if descriptor is not None:
            os.close(descriptor)
        try:
            os.unlink(temporary, dir_fd=root_fd)
        except FileNotFoundError:
            pass


def _publication_root_hook(stage: str, root_handle: RootHandle) -> None:
    """Synchronization point for deterministic replacement testing."""


def _verify_root_handle(root_handle: RootHandle) -> None:
    try:
        root_handle.verify()
    except TrainingStoreError as error:
        raise TrainingDataError(str(error)) from error


def _publication_lock(root: Path, *, create: bool):
    class _Lock:
        def __enter__(self):
            self.context = _secure_publication_lock(root, create=create)
            try:
                self.handle = self.context.__enter__()
            except TrainingStoreError as error:
                raise TrainingDataError(str(error)) from error
            return self.handle

        def __exit__(self, exc_type, exc, traceback):
            try:
                return self.context.__exit__(exc_type, exc, traceback)
            except TrainingStoreError as error:
                raise TrainingDataError(str(error)) from error
    return _Lock()


def _reader_lock(root: Path):
    class _Lock:
        def __enter__(self):
            self.context = _secure_publication_read_lock(root)
            try:
                self.handle = self.context.__enter__()
            except TrainingStoreError as error:
                raise TrainingDataError(str(error)) from error
            return self.handle

        def __exit__(self, exc_type, exc, traceback):
            try:
                return self.context.__exit__(exc_type, exc, traceback)
            except TrainingStoreError as error:
                raise TrainingDataError(str(error)) from error
    return _Lock()


def _reference_season_summary(dataset: TrainingDataset) -> dict[str, Any] | None:
    rows = tuple(row for row in dataset.all_rows if row.game_date.year <= 2025)
    if not rows:
        return None
    selected = dataset.select_through_season(2025)
    dates = [row.game_date for row in rows]
    source_hashes = tuple(sorted({value for row in rows for value in row.source_hashes}))
    return {
        "through_season": 2025,
        "training_hash": selected.training_hash,
        "row_counts": selected.row_counts,
        "min_game_date": min(dates).isoformat(),
        "max_game_date": max(dates).isoformat(),
        "source_hashes": list(source_hashes),
    }


def _validate_generation_at(
    generation_fd: int,
    generation_id: str,
    filenames: Iterable[str],
) -> tuple[str, dict[str, Any]]:
    manifest_fd = _open_secure_regular_at(generation_fd, _MANIFEST)
    try:
        manifest_bytes = _read_open_descriptor(manifest_fd, MAX_HISTORY_BYTES)
        manifest_hash = _hash_open_descriptor(manifest_fd)
        _verify_open_entry(generation_fd, _MANIFEST, manifest_fd)
    finally:
        os.close(manifest_fd)
    manifest = _json_from_bytes(manifest_bytes, "training manifest")
    if manifest_bytes != _canonical_bytes(manifest) + b"\n":
        raise TrainingDataError("training manifest must use canonical JSON encoding")
    if manifest.get("generation_id") != generation_id:
        raise TrainingDataError("training manifest generation ID mismatch")
    file_hashes = manifest.get("file_hashes")
    expected = set(filenames)
    if type(file_hashes) is not dict or set(file_hashes) != expected:
        raise TrainingDataError("training manifest file_hashes fields are invalid")
    for filename in sorted(expected):
        descriptor = _open_secure_regular_at(generation_fd, filename)
        try:
            if os.fstat(descriptor).st_size > MAX_PARQUET_FILE_BYTES:
                raise TrainingDataError("training Parquet exceeds physical size limit")
            if _hash_open_descriptor(descriptor) != file_hashes[filename]:
                raise TrainingDataError(f"training file hash mismatch: {filename}")
            _verify_open_entry(generation_fd, filename, descriptor)
        finally:
            os.close(descriptor)
    return manifest_hash, manifest


def _remove_generation_at(
    generations_fd: int,
    name: str,
    filenames: Iterable[str],
) -> None:
    try:
        directory_fd = _open_secure_directory_at(generations_fd, name)
    except FileNotFoundError:
        return
    try:
        for filename in (*tuple(filenames), _MANIFEST):
            try:
                os.unlink(filename, dir_fd=directory_fd)
            except FileNotFoundError:
                pass
    finally:
        os.close(directory_fd)
    os.rmdir(name, dir_fd=generations_fd)


def write_training_dataset(dataset: TrainingDataset, output_root: str | os.PathLike[str], *, builder_commit: str) -> TrainingPublication:
    if type(builder_commit) is not str or not _COMMIT.fullmatch(builder_commit):
        raise TrainingDataError("builder_commit must be a full Git SHA-1")
    if dataset.builder_commit is not None and dataset.builder_commit != builder_commit:
        raise TrainingDataError("training dataset builder_commit does not match publication builder_commit")
    rebuilt = _dataset_from_rows(
        dataset.all_rows, source_hash_ledger=dataset.source_hash_ledger,
        evidence_ledger=dataset.evidence_ledger,
        response_evidence_ledger=dataset.response_evidence_ledger,
    )
    if dataset.training_hash != rebuilt.training_hash:
        raise TrainingDataError("training hash does not match rows and ledgers")
    excluded_counts = _manifest_counts(dict(dataset.excluded_reasons), "excluded_counts", allow_zero=False)
    reference_summary = _reference_season_summary(dataset)
    if reference_summary is None:
        raise TrainingDataError("training publication requires rows through season 2025")
    provenance = {
        "builder_commit": builder_commit,
        "excluded_counts": excluded_counts,
        "reference_through_2025_hash": reference_summary["training_hash"],
        "logical_schema_hash": LOGICAL_SCHEMA_HASH,
        "logical_schema_version": TRAINING_LOGICAL_SCHEMA_VERSION,
    }
    schemas, schema_hashes, physical_schema_hash = _schema_maps(provenance)
    generation_digest = canonical_json_hash({
        "builder_commit": builder_commit, "training_hash": dataset.training_hash,
        "physical_schema_hash": physical_schema_hash,
    }).removeprefix("sha256:")
    generation_id = f"g-{generation_digest}"
    root = Path(output_root)
    with _publication_lock(root, create=True) as root_handle:
        _verify_root_handle(root_handle)
        generations_fd = _open_secure_directory_at(
            root_handle.root_fd, "generations", create=True,
        )
        os.fsync(generations_fd)
        os.close(generations_fd)
        try:
            current = _read_training_pointer(root_handle)
        except FileNotFoundError:
            current = None
        if current is not None:
            if current[0] != generation_id:
                raise TrainingDataError("conflicting existing training CURRENT pointer")
            with _OpenedTrainingGeneration(root_handle, root) as opened:
                _verify_root_handle(root_handle)
                return TrainingPublication(
                    opened.manifest_path, dataset.training_hash,
                    tuple(sorted(opened.manifest["file_hashes"].items())),
                )

        generations_fd = None
        temporary_fd = None
        temporary_name = f".generation-{os.getpid()}-{time.time_ns()}"
        filenames = {**_FAMILY_FILES, **_LEDGER_FILES}
        try:
            generations_fd = _open_secure_directory_at(root_handle.root_fd, "generations")
            try:
                destination_fd = _open_secure_directory_at(generations_fd, generation_id)
            except FileNotFoundError:
                os.mkdir(temporary_name, 0o700, dir_fd=generations_fd)
                temporary_fd = _open_secure_directory_at(generations_fd, temporary_name)
                grouped: dict[str, Sequence[Any]] = {
                    "starter-appearance": dataset.starter_appearances,
                    "team-game-segment": dataset.team_game_segments,
                    "reliever-appearance": dataset.reliever_appearances,
                    "bullpen-segment": dataset.bullpen_segments,
                    "source_hash_ledger": dataset.source_hash_ledger,
                    "evidence_ledger": dataset.evidence_ledger,
                    "response_evidence_ledger": dataset.response_evidence_ledger,
                }
                file_hashes: dict[str, str] = {}
                row_groups: dict[str, int] = {}
                for name, filename in filenames.items():
                    descriptor = _open_secure_regular_at(
                        temporary_fd, filename, write=True, create_exclusive=True,
                    )
                    try:
                        row_groups[filename] = _write_parquet_descriptor(
                            descriptor, grouped[name], schemas[name],
                        )
                        file_hashes[filename] = _hash_open_descriptor(descriptor)
                        _verify_open_entry(temporary_fd, filename, descriptor)
                    finally:
                        os.close(descriptor)
                dates = [row.game_date for row in dataset.all_rows]
                source_hashes = tuple(sorted({
                    value for item in dataset.source_hash_ledger for value in item.source_hashes
                } | {value for row in dataset.all_rows for value in row.source_hashes}))
                label_quality = Counter(row.label_availability_quality for row in dataset.all_rows)
                manifest = {
                    "schema_version": SCHEMA_VERSION,
                    "logical_schema_version": TRAINING_LOGICAL_SCHEMA_VERSION,
                    "logical_schema_hash": LOGICAL_SCHEMA_HASH,
                    "feature_schema_hash": FEATURE_SCHEMA_HASH,
                    "physical_schema_hash": physical_schema_hash,
                    "file_schema_hashes": {
                        ({**_FAMILY_FILES, **_LEDGER_FILES})[name]: value
                        for name, value in sorted(schema_hashes.items())
                    },
                    "parquet_writer": _parquet_writer_identity(),
                    "builder_commit": builder_commit,
                    "generation_id": generation_id,
                    "canonical_training_hash": dataset.training_hash,
                    "row_counts": dataset.row_counts,
                    "ledger_counts": {
                        "source_hash_ledger": len(dataset.source_hash_ledger),
                        "evidence_ledger": len(dataset.evidence_ledger),
                        "response_evidence_ledger": len(dataset.response_evidence_ledger),
                    },
                    "reference_through_2025": reference_summary,
                    "min_game_date": min(dates).isoformat(),
                    "max_game_date": max(dates).isoformat(),
                    "source_hashes": list(source_hashes),
                    "file_hashes": dict(sorted(file_hashes.items())),
                    "file_row_groups": dict(sorted(row_groups.items())),
                    "excluded_counts": excluded_counts,
                    "unavailable_counts": _training_unavailable_counts(dataset),
                    "label_availability_quality_counts": dict(sorted(label_quality.items())),
                }
                manifest_descriptor = _open_secure_regular_at(
                    temporary_fd, _MANIFEST, write=True, create_exclusive=True,
                )
                try:
                    manifest_bytes = _canonical_bytes(manifest) + b"\n"
                    if os.write(manifest_descriptor, manifest_bytes) != len(manifest_bytes):
                        raise TrainingDataError("training manifest short write")
                    os.fsync(manifest_descriptor)
                finally:
                    os.close(manifest_descriptor)
                os.fsync(temporary_fd)
                os.close(temporary_fd)
                temporary_fd = None
                try:
                    os.rename(
                        temporary_name, generation_id,
                        src_dir_fd=generations_fd, dst_dir_fd=generations_fd,
                    )
                except FileExistsError:
                    _remove_generation_at(generations_fd, temporary_name, filenames.values())
                os.fsync(generations_fd)
                destination_fd = _open_secure_directory_at(generations_fd, generation_id)
            try:
                manifest_hash, manifest = _validate_generation_at(
                    destination_fd, generation_id, filenames.values(),
                )
            finally:
                os.close(destination_fd)
        except TrainingStoreError as error:
            raise TrainingDataError(str(error)) from error
        finally:
            if temporary_fd is not None:
                os.close(temporary_fd)
            if generations_fd is not None:
                try:
                    _remove_generation_at(generations_fd, temporary_name, filenames.values())
                except (FileNotFoundError, OSError):
                    pass
                os.close(generations_fd)
        _publish_current_pointer(root_handle, generation_id, manifest_hash)
        _verify_root_handle(root_handle)
        manifest_path = root / "generations" / generation_id / _MANIFEST
        return TrainingPublication(
            manifest_path, dataset.training_hash, tuple(sorted(manifest["file_hashes"].items())),
        )


def _read_training_pointer(root_handle: RootHandle) -> tuple[str, str]:
    descriptor = None
    try:
        _verify_root_handle(root_handle)
        descriptor = _open_secure_regular_at(root_handle.root_fd, _CURRENT)
        data = _read_open_descriptor(descriptor, MAX_HISTORY_BYTES)
        raw = _json_from_bytes(data, "training CURRENT")
        _verify_open_entry(root_handle.root_fd, _CURRENT, descriptor)
        _verify_root_handle(root_handle)
    except TrainingStoreError as error:
        raise TrainingDataError(str(error)) from error
    finally:
        if descriptor is not None:
            os.close(descriptor)
    if type(raw) is not dict or set(raw) != {"generation_id", "manifest_hash"}:
        raise TrainingDataError("training CURRENT fields are invalid")
    generation_id = raw["generation_id"]
    manifest_hash = raw["manifest_hash"]
    if type(generation_id) is not str or not re.fullmatch(r"g-[0-9a-f]{64}", generation_id):
        raise TrainingDataError("training CURRENT generation ID is invalid")
    if type(manifest_hash) is not str or not _SHA256.fullmatch(manifest_hash):
        raise TrainingDataError("training CURRENT manifest hash is invalid")
    if data != _pointer_data(generation_id, manifest_hash):
        raise TrainingDataError("training CURRENT must use canonical JSON encoding")
    return generation_id, manifest_hash


class _OpenedTrainingGeneration:
    def __init__(
        self,
        root_handle: RootHandle,
        display_root: Path,
        *,
        pointer_name: str = _CURRENT,
    ):
        self.root_handle = root_handle
        self.root = display_root
        self.descriptors: list[int] = []
        self.files: dict[str, int] = {}
        if pointer_name not in {_CURRENT, "current"}:
            raise TrainingDataError("training pointer name is invalid")
        self.pointer_name = pointer_name
        try:
            _verify_root_handle(root_handle)
            self.root_fd = root_handle.root_fd
            current_fd = self._keep(
                _open_secure_regular_at(self.root_fd, self.pointer_name)
            )
            current_bytes = _read_open_descriptor(current_fd, MAX_HISTORY_BYTES)
            current = _json_from_bytes(current_bytes, "training CURRENT")
            if type(current) is not dict or set(current) != {"generation_id", "manifest_hash"}:
                raise TrainingDataError("training CURRENT fields are invalid")
            self.generation_id = current["generation_id"]
            self.manifest_hash = current["manifest_hash"]
            if type(self.generation_id) is not str or not re.fullmatch(r"g-[0-9a-f]{64}", self.generation_id):
                raise TrainingDataError("training CURRENT generation ID is invalid")
            if type(self.manifest_hash) is not str or not _SHA256.fullmatch(self.manifest_hash):
                raise TrainingDataError("training CURRENT manifest hash is invalid")
            if current_bytes != _pointer_data(self.generation_id, self.manifest_hash):
                raise TrainingDataError("training CURRENT must use canonical JSON encoding")
            _verify_open_entry(self.root_fd, self.pointer_name, current_fd)

            generations_fd = self._keep(_open_secure_directory_at(self.root_fd, "generations"))
            self.generation_fd = self._keep(
                _open_secure_directory_at(generations_fd, self.generation_id),
            )
            manifest_fd = self._keep(_open_secure_regular_at(self.generation_fd, _MANIFEST))
            self.manifest_bytes = _read_open_descriptor(manifest_fd, MAX_HISTORY_BYTES)
            if _hash_open_descriptor(manifest_fd) != self.manifest_hash:
                raise TrainingDataError("training manifest hash mismatch")
            _verify_open_entry(self.generation_fd, _MANIFEST, manifest_fd)
            self.manifest = _json_from_bytes(self.manifest_bytes, "training manifest")
            if self.manifest.get("generation_id") != self.generation_id:
                raise TrainingDataError("training manifest generation ID mismatch")
            file_hashes = self.manifest.get("file_hashes")
            expected = set((*_FAMILY_FILES.values(), *_LEDGER_FILES.values()))
            if type(file_hashes) is not dict or set(file_hashes) != expected:
                raise TrainingDataError("training manifest file_hashes fields are invalid")
            for filename in sorted(expected):
                digest = file_hashes[filename]
                if type(digest) is not str or not _SHA256.fullmatch(digest):
                    raise TrainingDataError("training manifest file hash is invalid")
                descriptor = self._keep(_open_secure_regular_at(self.generation_fd, filename))
                if os.fstat(descriptor).st_size > MAX_PARQUET_FILE_BYTES:
                    raise TrainingDataError("training Parquet exceeds physical size limit")
                if _hash_open_descriptor(descriptor) != digest:
                    raise TrainingDataError(f"training file hash mismatch: {filename}")
                _verify_open_entry(self.generation_fd, filename, descriptor)
                self.files[filename] = descriptor
            _verify_root_handle(root_handle)
            self.manifest_path = display_root / "generations" / self.generation_id / _MANIFEST
        except TrainingStoreError as error:
            self.close()
            raise TrainingDataError(str(error)) from error
        except BaseException:
            self.close()
            raise

    def _keep(self, descriptor: int) -> int:
        self.descriptors.append(descriptor)
        return descriptor

    def verify(self) -> None:
        for filename, descriptor in self.files.items():
            try:
                _verify_open_entry(self.generation_fd, filename, descriptor)
            except TrainingStoreError as error:
                raise TrainingDataError(str(error)) from error
        _verify_root_handle(self.root_handle)

    def close(self) -> None:
        for descriptor in reversed(getattr(self, "descriptors", ())):
            try:
                os.close(descriptor)
            except OSError:
                pass
        self.descriptors = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.close()


def _json_from_bytes(data: bytes, label: str) -> Any:
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=_unique_object)
    except (UnicodeDecodeError, json.JSONDecodeError, TrainingDataError) as error:
        raise TrainingDataError(f"invalid {label} JSON: {error}") from error


def _bounded_batch_values(batch: pa.RecordBatch) -> list[dict[str, Any]]:
    if batch.nbytes > MAX_PARQUET_BATCH_BYTES:
        raise TrainingDataError("training Parquet batch exceeds decoded size limit")
    for index in range(batch.num_rows):
        if batch.slice(index, 1).nbytes > MAX_PARQUET_CELL_BYTES:
            raise TrainingDataError("training Parquet row exceeds decoded size limit")
    return batch.to_pylist()


def _read_parquet_values(
    descriptor: int,
    schema: pa.Schema,
    expected_rows: int,
    expected_row_groups: int,
    *,
    columns: Sequence[str] | None = None,
) -> Iterable[dict[str, Any]]:
    with os.fdopen(os.dup(descriptor), "rb") as handle:
        parquet = pq.ParquetFile(handle)
        _preflight_parquet_file(
            parquet, schema, expected_rows, expected_row_groups,
            file_size=os.fstat(descriptor).st_size, columns=columns,
        )
        count = 0
        for batch in parquet.iter_batches(batch_size=PARQUET_BATCH_ROWS, columns=columns):
            for value in _bounded_batch_values(batch):
                count += 1
                if count > expected_rows:
                    raise TrainingDataError("training Parquet row count exceeds manifest")
                yield value
        if count != expected_rows:
            raise TrainingDataError("training Parquet row count mismatch")


def read_parquet_descriptor(
    descriptor: int,
    schema: pa.Schema,
    expected_rows: int,
    expected_row_groups: int,
    *,
    columns: Sequence[str] | None = None,
) -> tuple[dict[str, Any], ...]:
    """Strictly decode bounded Parquet data from one held file descriptor."""
    return tuple(_read_parquet_values(
        descriptor,
        schema,
        expected_rows,
        expected_row_groups,
        columns=columns,
    ))


def _preflight_parquet_file(
    parquet: pq.ParquetFile,
    schema: pa.Schema,
    expected_rows: int,
    expected_row_groups: int,
    *,
    file_size: int,
    columns: Sequence[str] | None = None,
) -> None:
    if parquet.num_row_groups > MAX_PARQUET_ROW_GROUPS:
        raise TrainingDataError("training Parquet row-group count exceeds maximum")
    if parquet.num_row_groups != expected_row_groups:
        raise TrainingDataError("training manifest row-group count mismatch")
    if not parquet.schema_arrow.equals(schema, check_metadata=True):
        raise TrainingDataError("training Parquet physical schema mismatch")
    if parquet.metadata.num_rows != expected_rows:
        raise TrainingDataError("training Parquet row count mismatch")
    selected = None if columns is None else set(columns)
    for group_index in range(parquet.num_row_groups):
        group = parquet.metadata.row_group(group_index)
        if group.num_rows < 0 or group.num_rows > MAX_ROWS:
            raise TrainingDataError("training Parquet row-group row count exceeds maximum")
        if group.total_byte_size < 0 or group.total_byte_size > MAX_PARQUET_ROW_GROUP_UNCOMPRESSED_BYTES:
            raise TrainingDataError("training Parquet row-group uncompressed size exceeds maximum")
        for column_index in range(group.num_columns):
            column = group.column(column_index)
            top_level = str(column.path_in_schema).split(".", 1)[0]
            if selected is not None and top_level not in selected:
                continue
            if column.num_values < 0 or column.num_values > MAX_PARQUET_COLUMN_VALUES:
                raise TrainingDataError("training Parquet column values exceed maximum")
            if (
                column.total_uncompressed_size < 0
                or column.total_uncompressed_size > MAX_PARQUET_COLUMN_UNCOMPRESSED_BYTES
            ):
                raise TrainingDataError("training Parquet column uncompressed size exceeds maximum")
            if column.total_compressed_size < 0 or column.total_compressed_size > file_size:
                raise TrainingDataError("training Parquet column compressed size is invalid")


def read_training_dataset(
    root: str | os.PathLike[str],
    *,
    expected_builder_commit: str | None = None,
) -> TrainingDataset:
    path = Path(root)
    with _reader_lock(path) as root_handle:
        with _OpenedTrainingGeneration(root_handle, path) as opened:
            return _read_training_dataset_opened(opened, expected_builder_commit)


def read_training_dataset_from_pointer(
    pointer: str | os.PathLike[str],
    *,
    expected_builder_commit: str | None = None,
) -> TrainingDataset:
    if Path(pointer).name != "current":
        raise TrainingDataError("calibration training pointer must be named current")
    return read_training_generation_snapshot(
        pointer,
        expected_builder_commit=expected_builder_commit,
    ).dataset


def _training_snapshot_hook(opened: _OpenedTrainingGeneration) -> None:
    """Synchronization point for locked snapshot replacement tests."""


def read_training_generation_snapshot(
    pointer: str | os.PathLike[str],
    *,
    expected_builder_commit: str | None = None,
) -> TrainingGenerationSnapshot:
    path = Path(pointer)
    if path.name not in {_CURRENT, "current"}:
        raise TrainingDataError("training snapshot pointer must be named CURRENT or current")
    root = path.parent
    with _reader_lock(root) as root_handle:
        with _OpenedTrainingGeneration(
            root_handle,
            root,
            pointer_name=path.name,
        ) as opened:
            _training_snapshot_hook(opened)
            dataset = _read_training_dataset_opened(opened, expected_builder_commit)
            return TrainingGenerationSnapshot(
                opened.generation_id,
                opened.manifest_hash,
                MappingProxyType(dict(opened.manifest)),
                opened.manifest_path,
                dataset,
            )


def _read_training_dataset_opened(
    opened: _OpenedTrainingGeneration,
    expected_builder_commit: str | None,
) -> TrainingDataset:
    dataset = _decode_training_dataset(
        opened.manifest,
        opened.manifest_bytes,
        opened.files,
        expected_builder_commit,
    )
    _reader_root_hook(opened.root_handle)
    opened.verify()
    return dataset


def read_training_dataset_from_descriptors(
    *,
    generation_id: str,
    manifest_hash: str,
    manifest_bytes: bytes,
    files: Mapping[str, int],
    expected_builder_commit: str | None = None,
) -> TrainingDataset:
    """Strictly validate and decode a v3 generation from held descriptors."""
    if type(generation_id) is not str or not re.fullmatch(r"g-[0-9a-f]{64}", generation_id):
        raise TrainingDataError("training generation ID is invalid")
    if type(manifest_hash) is not str or not _SHA256.fullmatch(manifest_hash):
        raise TrainingDataError("training manifest hash is invalid")
    if "sha256:" + hashlib.sha256(manifest_bytes).hexdigest() != manifest_hash:
        raise TrainingDataError("training manifest hash mismatch")
    raw = _json_from_bytes(manifest_bytes, "training manifest")
    if raw.get("generation_id") != generation_id:
        raise TrainingDataError("training manifest generation ID mismatch")
    file_hashes = raw.get("file_hashes")
    if (
        type(file_hashes) is not dict
        or set(file_hashes) != set(TRAINING_GENERATION_FILES)
        or set(files) != set(TRAINING_GENERATION_FILES)
    ):
        raise TrainingDataError("training descriptor file set is invalid")
    descriptor_identity: dict[str, tuple[int, int]] = {}
    for filename in TRAINING_GENERATION_FILES:
        descriptor = files[filename]
        try:
            info = _validate_regular_descriptor(descriptor, filename)
        except TrainingStoreError as error:
            raise TrainingDataError(str(error)) from error
        if info.st_size > MAX_PARQUET_FILE_BYTES:
            raise TrainingDataError("training Parquet exceeds physical size limit")
        if _hash_open_descriptor(descriptor) != file_hashes[filename]:
            raise TrainingDataError(f"training file hash mismatch: {filename}")
        descriptor_identity[filename] = (info.st_dev, info.st_ino)
    dataset = _decode_training_dataset(
        raw, manifest_bytes, files, expected_builder_commit,
    )
    for filename in TRAINING_GENERATION_FILES:
        descriptor = files[filename]
        info = os.fstat(descriptor)
        if (
            (info.st_dev, info.st_ino) != descriptor_identity[filename]
            or _hash_open_descriptor(descriptor) != file_hashes[filename]
        ):
            raise TrainingDataError(
                f"training descriptor changed during secure read: {filename}"
            )
    return dataset


def _decode_training_dataset(
    raw: Mapping[str, Any],
    manifest_bytes: bytes,
    files: Mapping[str, int],
    expected_builder_commit: str | None,
) -> TrainingDataset:
    expected_fields = {
        "schema_version", "logical_schema_version", "logical_schema_hash", "feature_schema_hash",
        "physical_schema_hash", "file_schema_hashes", "parquet_writer", "builder_commit",
        "generation_id", "canonical_training_hash", "row_counts", "ledger_counts",
        "reference_through_2025",
        "min_game_date", "max_game_date", "source_hashes", "file_hashes", "file_row_groups",
        "excluded_counts", "unavailable_counts", "label_availability_quality_counts",
    }
    if type(raw) is not dict or set(raw) != expected_fields:
        raise TrainingDataError("training manifest fields are invalid")
    if manifest_bytes != _canonical_bytes(raw) + b"\n":
        raise TrainingDataError("training manifest must use canonical JSON encoding")
    writer_identity = raw["parquet_writer"]
    expected_writer_fields = {*_PARQUET_WRITER, "batch_rows"}
    if type(writer_identity) is not dict or set(writer_identity) != expected_writer_fields:
        raise TrainingDataError("training manifest Parquet writer fields are invalid")
    batch_rows = writer_identity.get("batch_rows")
    if type(batch_rows) is not int or not 1 <= batch_rows <= MAX_ROWS:
        raise TrainingDataError("training manifest Parquet batch size is invalid")
    if {key: writer_identity[key] for key in _PARQUET_WRITER} != dict(_PARQUET_WRITER):
        raise TrainingDataError("training manifest Parquet writer version/options mismatch")
    if (
        raw["schema_version"] != SCHEMA_VERSION
        or raw["logical_schema_version"] != TRAINING_LOGICAL_SCHEMA_VERSION
        or raw["logical_schema_hash"] != LOGICAL_SCHEMA_HASH
        or raw["feature_schema_hash"] != FEATURE_SCHEMA_HASH
    ):
        raise TrainingDataError("training manifest schema or writer mismatch")
    builder_commit = raw["builder_commit"]
    if type(builder_commit) is not str or not _COMMIT.fullmatch(builder_commit):
        raise TrainingDataError("training manifest builder_commit must be a full Git SHA-1")
    if expected_builder_commit is not None:
        if type(expected_builder_commit) is not str or not _COMMIT.fullmatch(expected_builder_commit):
            raise TrainingDataError("expected active builder commit must be a full Git SHA-1")
        if builder_commit != expected_builder_commit:
            raise TrainingDataError("training manifest does not match the active builder commit")
    row_counts = _manifest_counts(raw["row_counts"], "row_counts", keys=set(_FAMILY_FILES), allow_zero=True)
    ledger_counts = _manifest_counts(raw["ledger_counts"], "ledger_counts", keys=set(_LEDGER_FILES), allow_zero=True)
    row_groups = _manifest_row_groups(raw["file_row_groups"])
    excluded_counts = _manifest_counts(raw["excluded_counts"], "excluded_counts", allow_zero=False)
    unavailable_counts = _manifest_counts(raw["unavailable_counts"], "unavailable_counts", allow_zero=False)
    quality_counts = _manifest_counts(raw["label_availability_quality_counts"], "label availability quality counts", allow_zero=False)
    source_hashes = _hashes(raw["source_hashes"], "training manifest source hashes")
    min_game_date = _date(raw["min_game_date"], "training manifest min_game_date")
    max_game_date = _date(raw["max_game_date"], "training manifest max_game_date")
    if min_game_date > max_game_date:
        raise TrainingDataError("training manifest date range is invalid")
    provenance = {
        "builder_commit": builder_commit,
        "excluded_counts": excluded_counts,
        "reference_through_2025_hash": raw["reference_through_2025"].get("training_hash") if type(raw["reference_through_2025"]) is dict else None,
        "logical_schema_hash": LOGICAL_SCHEMA_HASH,
        "logical_schema_version": TRAINING_LOGICAL_SCHEMA_VERSION,
    }
    schemas, schema_hashes, physical_schema_hash = _schema_maps(
        provenance, writer_identity=writer_identity,
    )
    expected_schema_hashes = {
        ({**_FAMILY_FILES, **_LEDGER_FILES})[name]: digest for name, digest in schema_hashes.items()
    }
    if raw["file_schema_hashes"] != expected_schema_hashes or raw["physical_schema_hash"] != physical_schema_hash:
        raise TrainingDataError("training manifest physical schema fingerprint mismatch")
    family_types = {
        "starter-appearance": StarterAppearanceRow,
        "team-game-segment": TeamGameSegmentRow,
        "reliever-appearance": RelieverAppearanceRow,
        "bullpen-segment": BullpenSegmentRow,
    }
    rows: list[TrainingRow] = []
    for family, filename in _FAMILY_FILES.items():
        for value in _read_parquet_values(
            files[filename], schemas[family], row_counts[family], row_groups[filename],
        ):
            row = _row_from_json(_arrow_row_to_json(value))
            if type(row) is not family_types[family]:
                raise TrainingDataError("training Parquet row family mismatch")
            rows.append(row)
    source_filename = _LEDGER_FILES["source_hash_ledger"]
    evidence_filename = _LEDGER_FILES["evidence_ledger"]
    response_filename = _LEDGER_FILES["response_evidence_ledger"]
    source_ledger = tuple(
        SourceHashSet(value["set_hash"], tuple(value["source_hashes"]))
        for value in _read_parquet_values(
            files[source_filename], schemas["source_hash_ledger"],
            ledger_counts["source_hash_ledger"], row_groups[source_filename],
        )
    )
    evidence_ledger = tuple(
        EvidenceNode(**value) for value in _read_parquet_values(
            files[evidence_filename], schemas["evidence_ledger"],
            ledger_counts["evidence_ledger"], row_groups[evidence_filename],
        )
    )
    response_ledger = tuple(
        ResponseEvidenceNode(**value) for value in _read_parquet_values(
            files[response_filename], schemas["response_evidence_ledger"],
            ledger_counts["response_evidence_ledger"], row_groups[response_filename],
        )
    )
    dataset = _dataset_from_rows(
        rows, source_hash_ledger=source_ledger, evidence_ledger=evidence_ledger,
        response_evidence_ledger=response_ledger,
    )
    if dataset.training_hash != raw["canonical_training_hash"]:
        raise TrainingDataError("canonical training hash mismatch")
    dates = [row.game_date for row in dataset.all_rows]
    if dataset.row_counts != row_counts or not dates or min(dates) != min_game_date or max(dates) != max_game_date:
        raise TrainingDataError("training manifest row/date summaries do not match rows")
    actual_sources = tuple(sorted({
        value for item in dataset.source_hash_ledger for value in item.source_hashes
    } | {value for row in dataset.all_rows for value in row.source_hashes}))
    if source_hashes != actual_sources:
        raise TrainingDataError("training manifest source hashes do not match rows and ledgers")
    if unavailable_counts != _training_unavailable_counts(dataset):
        raise TrainingDataError("training manifest unavailable_counts do not match rows")
    if quality_counts != dict(sorted(Counter(row.label_availability_quality for row in dataset.all_rows).items())):
        raise TrainingDataError("training manifest label availability quality counts do not match rows")
    if raw["reference_through_2025"] != _reference_season_summary(dataset):
        raise TrainingDataError("training manifest through-2025 summary does not match rows")
    return TrainingDataset(
        dataset.starter_appearances, dataset.team_game_segments, dataset.reliever_appearances,
        dataset.bullpen_segments, dataset.training_hash, tuple(sorted(excluded_counts.items())),
        builder_commit, dataset.source_hash_ledger, dataset.evidence_ledger,
        dataset.response_evidence_ledger,
    )


def read_reference_training_dataset(
    root: str | os.PathLike[str],
    *,
    through_season: int,
    expected_builder_commit: str | None = None,
) -> ReferenceTrainingDataset:
    """Scan projected reference columns without materializing feature histories."""
    if through_season != 2025:
        raise TrainingDataError("reference training projection supports through-season 2025 only")
    path = Path(root)
    with _reader_lock(path) as root_handle:
        with _OpenedTrainingGeneration(root_handle, path) as opened:
            return _read_reference_training_dataset_opened(
                opened, through_season, expected_builder_commit,
            )


def _read_reference_training_dataset_opened(
    opened: _OpenedTrainingGeneration,
    through_season: int,
    expected_builder_commit: str | None,
) -> ReferenceTrainingDataset:
    raw = opened.manifest
    if opened.manifest_bytes != _canonical_bytes(raw) + b"\n":
        raise TrainingDataError("training manifest must use canonical JSON encoding")
    builder_commit = raw.get("builder_commit")
    if type(builder_commit) is not str or not _COMMIT.fullmatch(builder_commit):
        raise TrainingDataError("training manifest builder_commit must be a full Git SHA-1")
    if expected_builder_commit is not None and builder_commit != expected_builder_commit:
        raise TrainingDataError("training manifest does not match the active builder commit")
    excluded_counts = _manifest_counts(raw.get("excluded_counts"), "excluded_counts", allow_zero=False)
    summary = raw.get("reference_through_2025")
    expected_summary_fields = {
        "through_season", "training_hash", "row_counts", "min_game_date", "max_game_date", "source_hashes",
    }
    if type(summary) is not dict or set(summary) != expected_summary_fields or summary["through_season"] != 2025:
        raise TrainingDataError("training manifest through-2025 summary fields are invalid")
    if type(summary["training_hash"]) is not str or not _SHA256.fullmatch(summary["training_hash"]):
        raise TrainingDataError("training manifest through-2025 hash is invalid")
    summary_counts = _manifest_counts(
        summary["row_counts"], "through-2025 row_counts", keys=set(_FAMILY_FILES), allow_zero=True,
    )
    summary_sources = _hashes(summary["source_hashes"], "through-2025 source hashes")
    summary_first = _date(summary["min_game_date"], "through-2025 min_game_date")
    summary_last = _date(summary["max_game_date"], "through-2025 max_game_date")
    if summary_first.year != 2024 or summary_last.year != 2025 or summary_first > summary_last:
        raise TrainingDataError("training manifest through-2025 date range is invalid")
    writer_identity = raw.get("parquet_writer")
    if type(writer_identity) is not dict or set(writer_identity) != {*_PARQUET_WRITER, "batch_rows"}:
        raise TrainingDataError("training manifest Parquet writer fields are invalid")
    if {key: writer_identity[key] for key in _PARQUET_WRITER} != dict(_PARQUET_WRITER):
        raise TrainingDataError("training manifest Parquet writer version/options mismatch")
    provenance = {
        "builder_commit": builder_commit,
        "excluded_counts": excluded_counts,
        "reference_through_2025_hash": summary["training_hash"],
        "logical_schema_hash": LOGICAL_SCHEMA_HASH,
        "logical_schema_version": TRAINING_LOGICAL_SCHEMA_VERSION,
    }
    schemas, schema_hashes, physical_schema_hash = _schema_maps(
        provenance, writer_identity=writer_identity,
    )
    expected_schema_hashes = {
        ({**_FAMILY_FILES, **_LEDGER_FILES})[name]: digest for name, digest in schema_hashes.items()
    }
    if raw.get("file_schema_hashes") != expected_schema_hashes or raw.get("physical_schema_hash") != physical_schema_hash:
        raise TrainingDataError("training manifest physical schema fingerprint mismatch")
    full_counts = _manifest_counts(raw.get("row_counts"), "row_counts", keys=set(_FAMILY_FILES), allow_zero=True)
    row_groups = _manifest_row_groups(raw.get("file_row_groups"))
    columns = [
        "game_id", "game_date", "label_available_at", "source_hashes",
        "feature_schema_hash", "regular_season", "completion_status", "segment_id", "labels",
    ]
    actual_counts = Counter()
    dates: list[date] = []
    source_values: set[str] = set()
    team_rows: list[ReferenceTeamStatRow] = []
    bullpen_rows: list[ReferenceBullpenStatRow] = []
    for family, filename in _FAMILY_FILES.items():
        for value in _read_parquet_values(
            opened.files[filename], schemas[family], full_counts[family], row_groups[filename],
            columns=columns,
        ):
            game_date = value["game_date"]
            if game_date.year > through_season:
                continue
            if game_date.year not in (2024, 2025):
                raise TrainingDataError("reference projection contains a non-2024/2025 row")
            if value["regular_season"] is not True or value["completion_status"] != "final":
                raise TrainingDataError("reference projection contains a nonregular or incomplete row")
            label_at = _aware_kst(value["label_available_at"], "label_available_at")
            if label_at >= datetime(2026, 1, 1, tzinfo=KST):
                raise TrainingDataError("reference projection label is unavailable by cutoff")
            hashes = tuple(value["source_hashes"])
            _hashes(hashes, "reference projection source hashes")
            if value["feature_schema_hash"] != FEATURE_SCHEMA_HASH:
                raise TrainingDataError("reference projection feature schema hash mismatch")
            actual_counts[family] += 1
            dates.append(game_date)
            source_values.update(hashes)
            if family == "team-game-segment" and value["segment_id"] == "full_game":
                labels = _labels_from_json(TeamGameLabels, value["labels"])
                _validate_reference_team_labels(labels, hashes)
                team_rows.append(ReferenceTeamStatRow(
                    value["game_id"], game_date, label_at, hashes,
                    value["feature_schema_hash"], True, "final", "full_game", labels,
                ))
            elif family == "bullpen-segment":
                raw_labels = dict(value["labels"])
                raw_labels["role_mixture"] = [
                    [item["role"], item["count"]] for item in raw_labels["role_mixture"]
                ]
                labels = _labels_from_json(BullpenLabels, raw_labels)
                _validate_reference_bullpen_labels(labels)
                bullpen_rows.append(ReferenceBullpenStatRow(
                    value["game_id"], game_date, label_at, hashes,
                    value["feature_schema_hash"], True, "final", labels,
                ))
    if {family: actual_counts[family] for family in _FAMILY_FILES} != summary_counts:
        raise TrainingDataError("training through-2025 projected row counts mismatch")
    if not dates or min(dates) != summary_first or max(dates) != summary_last:
        raise TrainingDataError("training through-2025 projected date range mismatch")
    if tuple(sorted(source_values)) != summary_sources:
        raise TrainingDataError("training through-2025 projected source hashes mismatch")
    _reader_root_hook(opened.root_handle)
    opened.verify()
    return ReferenceTrainingDataset(
        tuple(team_rows), tuple(bullpen_rows), summary["training_hash"],
        tuple(sorted(summary_counts.items())), summary_sources,
        summary_first, summary_last, builder_commit,
    )


def _reader_root_hook(root_handle: RootHandle) -> None:
    """Synchronization point for deterministic replacement testing."""


def _validate_reference_team_labels(labels: TeamGameLabels, source_hashes: tuple[str, ...]) -> None:
    for name in ("traffic", "hits", "walks", "hit_by_pitch", "extra_base_hits", "home_runs", "gdp", "lob", "runs"):
        _bounded_int(getattr(labels, name), f"reference team {name}", 0, 1_000_000)
    if labels.traffic != labels.hits + labels.walks + labels.hit_by_pitch:
        raise TrainingDataError("reference team traffic labels are incoherent")
    if labels.home_runs > labels.extra_base_hits or labels.extra_base_hits > labels.hits:
        raise TrainingDataError("reference team hit labels are incoherent")
    for item in labels.re_observations:
        _bounded_int(item.outs, "reference RE outs", 0, 2)
        _bounded_int(item.base_mask, "reference RE base mask", 0, 7)
        _bounded_int(item.runs_to_end, "reference RE runs", 0, 100)
        if not item.source_hashes or any(value not in source_hashes for value in item.source_hashes):
            raise TrainingDataError("reference RE source hashes are not represented")


def _validate_reference_bullpen_labels(labels: BullpenLabels) -> None:
    outs = _bounded_int(labels.outs, "reference bullpen outs", 0, 1_000_000)
    if type(labels.innings) is not float or not math.isfinite(labels.innings) or labels.innings != outs / 3.0:
        raise TrainingDataError("reference bullpen innings are incoherent")
    _bounded_int(labels.runs, "reference bullpen runs", 0, 1_000_000)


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


def _manifest_row_groups(value: Any) -> dict[str, int]:
    expected = set((*_FAMILY_FILES.values(), *_LEDGER_FILES.values()))
    counts = _manifest_counts(value, "file_row_groups", keys=expected, allow_zero=True)
    if any(count > MAX_PARQUET_ROW_GROUPS for count in counts.values()):
        raise TrainingDataError("training manifest file_row_groups count exceeds maximum")
    return counts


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
        reference = _json_object(values["prior_evidence"], {"head", "count"}, "prior evidence reference fields")
        values["prior_evidence"] = EvidenceReference(reference["head"], reference["count"])
    for name in ("pitch_responses", "velocity_responses"):
        if name in values:
            response_rows = _json_list(values[name], name, 1_000)
            responses: list[ResponseFeature] = []
            for item in response_rows:
                item = _json_object(item, {"label", "opportunities", "avg"}, "response fields")
                responses.append(ResponseFeature(item["label"], item["opportunities"], item["avg"]))
            values[name] = tuple(responses)
    if "pitch_response_evidence" in values:
        reference = _json_object(
            values["pitch_response_evidence"], {"head", "count"},
            "pitch response evidence reference fields",
        )
        values["pitch_response_evidence"] = ResponseEvidenceReference(reference["head"], reference["count"])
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
    "FEATURE_SCHEMA_HASH", "BullpenSegmentRow", "NormalizedHandoffLabel", "NormalizedHistoricalGame", "RunExpectancyObservation",
    "StarterAppearanceRow", "TeamGameSegmentRow", "TrainingDataError", "TrainingDataset",
    "TRAINING_GENERATION_FILES", "TrainingGenerationSnapshot",
    "RUN_CONVERSION_MINIMUM_TRAINING_ROWS",
    "RUN_CONVERSION_MINIMUM_VISUAL_PLAYERS", "RUN_CONVERSION_MAX_COUNT",
    "build_training_rows", "load_normalized_history", "parse_normalized_game", "read_training_dataset",
    "read_parquet_descriptor", "read_training_dataset_from_descriptors",
    "read_training_dataset_from_pointer",
    "read_training_generation_snapshot", "validate_training_rows",
    "write_parquet_descriptor", "write_training_dataset",
]
