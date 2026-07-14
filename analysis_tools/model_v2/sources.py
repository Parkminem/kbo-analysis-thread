"""Cache-first source adapters and availability preflight for KBO model V2."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, fields, is_dataclass
from datetime import date, datetime, time, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import tempfile
from types import MappingProxyType
from typing import Any
from zoneinfo import ZoneInfo

import requests


KST = timezone(timedelta(hours=9))
NAVER_BASE_URL = "https://api-gw.sports.naver.com/schedule/games"
USER_AGENT = "KBO-Model-Audit/2.0 (cache-fill; contact: local-operator)"

MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_SNAPSHOT_BYTES = 8 * 1024 * 1024
MAX_LOCAL_FILE_BYTES = 16 * 1024 * 1024
MAX_SESSION_LINE_BYTES = 4 * 1024 * 1024
MAX_SESSION_MESSAGES = 100_000
MAX_ROWS = 10_000
MAX_DATE_RANGE_DAYS = 366
MAX_TEXT = 2048

_SAFE_COMPONENT = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._:-]{0,126}[A-Za-z0-9])?$")
_GAME_ID = re.compile(r"^\d{8}-[A-Z0-9]+-[A-Z0-9]+$")
_SHA256 = re.compile(r"^sha256:[0-9a-f]{64}$")
_FINAL_RESULTS = frozenset({"single", "double", "triple", "home_run", "out", "field_out", "strikeout", "error", "walk", "hit_by_pitch", "sacrifice"})
_HIT_RESULTS = frozenset({"single", "double", "triple", "home_run"})

TEAM_ALIASES = {
    "HH": "HH", "한화": "HH", "HANWHA": "HH", "HANWHA EAGLES": "HH",
    "LG": "LG", "LG TWINS": "LG",
    "KIA": "KIA", "HT": "KIA", "KIA TIGERS": "KIA",
    "KT": "KT", "KT WIZ": "KT",
    "SSG": "SSG", "SK": "SSG", "SSG LANDERS": "SSG",
    "NC": "NC", "NC DINOS": "NC",
    "LT": "LT", "롯데": "LT", "LOTTE": "LT", "LOTTE GIANTS": "LT",
    "OB": "OB", "두산": "OB", "DOOSAN": "OB", "DOOSAN BEARS": "OB",
    "SS": "SS", "삼성": "SS", "SAMSUNG": "SS", "SAMSUNG LIONS": "SS",
    "WO": "WO", "키움": "WO", "KIWOOM": "WO", "KIWOOM HEROES": "WO",
}

SOURCE_PRIORITY = MappingProxyType({
    "naver_record": 100,
    "naver_relay": 95,
    "naver_schedule": 90,
    "naver_lineup": 80,
    "lineup": 70,
    "visualbaseball": 60,
    "batting_cycle": 55,
    "market": 40,
})

TEAM_MESSAGE_ALIASES = MappingProxyType({
    "HH": ("HH", "한화"), "LG": ("LG",), "KIA": ("KIA",),
    "KT": ("KT",), "SSG": ("SSG",), "NC": ("NC",),
    "LT": ("LT", "롯데"), "OB": ("OB", "두산"),
    "SS": ("SS", "삼성"), "WO": ("WO", "키움"),
})


class SourceError(Exception):
    """Base class for expected source-adapter failures."""


class SourceValidationError(ValueError, SourceError):
    """A source payload does not satisfy its strict contract."""


class UnsafeSourcePathError(SourceValidationError):
    """A cache path component is unsafe."""


class SourceCacheError(SourceError):
    """A persisted source snapshot is missing or corrupt."""


class HttpResponseError(SourceError):
    """A public HTTP response failed bounded validation."""


class ApprovedExclusionsError(SourceValidationError):
    """The reviewed exclusions file is malformed or over-broad."""


@dataclass(frozen=True)
class ScheduleRecord:
    game_id: str
    source_game_id: str
    game_date: date
    away_team_id: str
    home_team_id: str
    venue: str | None
    first_pitch: datetime
    official_status: str


@dataclass(frozen=True)
class LineupPlayer:
    game_id: str
    source_player_id: str
    player_name: str
    team_id: str
    batting_order: int | None
    handedness: str | None
    position: str
    starter: bool


@dataclass(frozen=True)
class PreviewStarter:
    team_id: str
    source_player_id: str
    player_name: str
    handedness: str | None


@dataclass(frozen=True)
class PreviewRecord:
    game_id: str
    starters: tuple[PreviewStarter, ...]


@dataclass(frozen=True)
class TeamBattingLine:
    team_id: str
    runs: int
    hits: int
    walks: int
    home_runs: int


@dataclass(frozen=True)
class PitcherAppearance:
    team_id: str
    source_player_id: str
    player_name: str
    starter: bool
    outs: int
    runs: int


@dataclass(frozen=True)
class RecordRecord:
    game_id: str
    team_batting: tuple[TeamBattingLine, ...]
    pitcher_appearances: tuple[PitcherAppearance, ...]


@dataclass(frozen=True)
class RelayEvent:
    game_id: str
    source_event_id: str
    inning: int
    half: str
    outs: int | None
    bases: tuple[bool | None, bool | None, bool | None]
    description: str


@dataclass(frozen=True)
class PitchEvent:
    source_event_id: str
    source_game_id: str
    inning: int
    half: str
    outs: int | None
    batter_id: str
    pitcher_id: str
    pitch_type: str | None
    velocity: float | None
    velocity_band: str | None
    result: str
    event_at: datetime | None

    def canonical_data(self) -> dict[str, Any]:
        return _jsonable(self)


@dataclass(frozen=True)
class ResponseStat:
    label: str
    opportunities: int
    avg: float


@dataclass(frozen=True)
class ReconstructionCoverage:
    event_count: int
    first_event_at: datetime | None
    last_event_at: datetime | None
    target_first_pitch: datetime


@dataclass(frozen=True)
class HistoricalResponseReconstruction:
    available: bool
    batter_id: str
    pitch_responses: tuple[ResponseStat, ...]
    velocity_responses: tuple[ResponseStat, ...]
    coverage: ReconstructionCoverage
    source_event_hashes: tuple[str, ...]
    unavailable_reason: str | None


@dataclass(frozen=True)
class CachedSnapshot:
    path: Path
    payload_hash: str
    written: bool


@dataclass(frozen=True)
class CacheFillResult:
    snapshots: tuple[CachedSnapshot, ...]
    snapshots_available: int
    cache_hits: int

    @property
    def snapshots_written(self) -> int:
        return sum(snapshot.written for snapshot in self.snapshots)


@dataclass(frozen=True)
class RawEnvelope:
    endpoint: str
    request_params: Mapping[str, Any]
    fetched_at: datetime
    http_metadata: Mapping[str, Any]
    payload_hash: str
    payload: Any
    normalized: tuple[Any, ...]

    @property
    def params(self) -> Mapping[str, Any]:
        return self.request_params


@dataclass(frozen=True)
class HttpJsonResult:
    payload: Any
    http_metadata: Mapping[str, Any]


@dataclass(frozen=True)
class SourceEvidence:
    source_kind: str
    raw_hash: str
    normalized_hash: str
    source_path: Path
    embedded_timestamp: datetime | None
    priority: int
    available: bool
    flags: tuple[str, ...]


@dataclass(frozen=True)
class MergedSourceEvidence:
    selected: SourceEvidence
    evidence: tuple[SourceEvidence, ...]
    flags: tuple[str, ...]


@dataclass(frozen=True)
class SessionMessageLocation:
    timestamp: datetime
    role: str
    record_type: str
    line_number: int
    byte_offset: int


@dataclass(frozen=True)
class SessionInventory:
    first_timestamp: datetime
    last_timestamp: datetime
    audit_window_covered: bool
    candidate_messages: Mapping[str, tuple[SessionMessageLocation, ...]]
    skipped_oversized_lines: int
    malformed_lines: int


def canonical_json_hash(value: Any) -> str:
    encoded = _canonical_bytes(value)
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


class SourceSnapshotCache:
    """Create-once snapshots under source/date/game/kind.json."""

    def __init__(self, root: str | os.PathLike[str], *, clock: Callable[[], datetime] | None = None) -> None:
        self.root = Path(os.path.abspath(os.fspath(root)))
        self._clock = clock or (lambda: datetime.now(KST))

    def path_for(self, source: str, game_date: date, game_id: str, kind: str) -> Path:
        if type(game_date) is not date:
            raise SourceValidationError("game_date must be a date")
        return self.root / _component(source, "source") / game_date.isoformat() / _component(game_id, "game_id") / f"{_component(kind, 'kind')}.json"

    def exists(self, source: str, game_date: date, game_id: str, kind: str) -> bool:
        return self.path_for(source, game_date, game_id, kind).is_file()

    def store(
        self,
        *,
        source: str,
        game_date: date,
        game_id: str,
        kind: str,
        endpoint: str,
        params: Mapping[str, Any],
        payload: Any,
        http_metadata: Mapping[str, Any],
        normalized: Iterable[Any],
    ) -> CachedSnapshot:
        if type(endpoint) is not str or not endpoint.startswith("https://") or len(endpoint) > MAX_TEXT:
            raise SourceValidationError("endpoint must be a bounded HTTPS URL")
        if not isinstance(params, Mapping) or len(params) > 32:
            raise SourceValidationError("request params must be a bounded mapping")
        payload_bytes = _canonical_bytes(payload)
        if len(payload_bytes) > MAX_SNAPSHOT_BYTES:
            raise SourceValidationError("payload exceeds snapshot size limit")
        rows = tuple(normalized)
        if len(rows) > MAX_ROWS:
            raise SourceValidationError("normalized row count exceeds maximum")
        fetched_at = _kst(self._clock(), "fetched_at")
        payload_hash = "sha256:" + hashlib.sha256(payload_bytes).hexdigest()
        bounded_http = _bounded_http_metadata(http_metadata)
        envelope = {
            "endpoint": endpoint,
            "request_params": _jsonable(dict(params)),
            "fetched_at": fetched_at.isoformat(),
            "http_metadata": bounded_http,
            "payload_hash": payload_hash,
            "payload": _jsonable(payload),
            "normalized": [_jsonable(row) for row in rows],
        }
        path = self.path_for(source, game_date, game_id, kind)
        if path.exists():
            existing = self.read(source, game_date, game_id, kind)
            if existing.payload_hash != payload_hash:
                raise FileExistsError(f"snapshot path contains a different payload: {path}")
            return CachedSnapshot(path, payload_hash, False)
        _publish_create_once(path, _canonical_bytes(envelope) + b"\n")
        return CachedSnapshot(path, payload_hash, True)

    def read(self, source: str, game_date: date, game_id: str, kind: str) -> RawEnvelope:
        path = self.path_for(source, game_date, game_id, kind)
        raw = _read_bounded_json(path, MAX_SNAPSHOT_BYTES)
        required = {"endpoint", "request_params", "fetched_at", "http_metadata", "payload_hash", "payload", "normalized"}
        if type(raw) is not dict or set(raw) != required:
            raise SourceCacheError(f"source snapshot has invalid envelope fields: {path}")
        if not _SHA256.fullmatch(raw["payload_hash"] if type(raw["payload_hash"]) is str else ""):
            raise SourceCacheError(f"source snapshot has invalid payload hash: {path}")
        if canonical_json_hash(raw["payload"]) != raw["payload_hash"]:
            raise SourceCacheError(f"source snapshot payload hash mismatch: {path}")
        try:
            fetched_at = _parse_timestamp(raw["fetched_at"], require_kst=True)
        except SourceValidationError as error:
            raise SourceCacheError(str(error)) from error
        if type(raw["normalized"]) is not list or len(raw["normalized"]) > MAX_ROWS:
            raise SourceCacheError("source snapshot normalized rows are invalid")
        return RawEnvelope(
            endpoint=_text(raw["endpoint"], "endpoint"),
            request_params=_freeze_json(raw["request_params"]),
            fetched_at=fetched_at,
            http_metadata=_freeze_json(raw["http_metadata"]),
            payload_hash=raw["payload_hash"],
            payload=_freeze_json(raw["payload"]),
            normalized=tuple(_freeze_json(row) for row in raw["normalized"]),
        )


class NaverHttpClient:
    def __init__(
        self,
        *,
        transport: Any | None = None,
        connect_timeout: float = 3.05,
        read_timeout: float = 10.0,
        max_attempts: int = 3,
        backoff_seconds: float = 0.25,
        rate_limit_seconds: float = 0.1,
        sleep: Callable[[float], None] | None = None,
        max_response_bytes: int = MAX_RESPONSE_BYTES,
    ) -> None:
        if not (0 < connect_timeout <= 30 and 0 < read_timeout <= 120):
            raise ValueError("HTTP timeouts are out of bounds")
        if type(max_attempts) is not int or not 1 <= max_attempts <= 5:
            raise ValueError("max_attempts must be between 1 and 5")
        if not 0 <= backoff_seconds <= 10 or not 0 <= rate_limit_seconds <= 10:
            raise ValueError("HTTP delay is out of bounds")
        if type(max_response_bytes) is not int or not 1024 <= max_response_bytes <= 16 * 1024 * 1024:
            raise ValueError("max_response_bytes is out of bounds")
        self.transport = transport or requests.Session()
        self.timeout = (float(connect_timeout), float(read_timeout))
        self.max_attempts = max_attempts
        self.backoff_seconds = float(backoff_seconds)
        self.rate_limit_seconds = float(rate_limit_seconds)
        self.sleep = sleep or __import__("time").sleep
        self.max_response_bytes = max_response_bytes

    def get_json(self, endpoint: str, params: Mapping[str, Any]) -> HttpJsonResult:
        if type(endpoint) is not str or not endpoint.startswith(NAVER_BASE_URL):
            raise SourceValidationError("Naver endpoint is not allowlisted")
        last_error: Exception | None = None
        for attempt in range(self.max_attempts):
            if attempt:
                self.sleep(self.backoff_seconds * (2 ** (attempt - 1)))
            try:
                if self.rate_limit_seconds:
                    self.sleep(self.rate_limit_seconds)
                response = self.transport.get(
                    endpoint,
                    params=dict(params),
                    headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
                    timeout=self.timeout,
                    stream=True,
                )
                try:
                    return self._validate(response)
                finally:
                    close = getattr(response, "close", None)
                    if callable(close):
                        close()
            except HttpResponseError as error:
                last_error = error
                if not _retryable_response_error(error) or attempt + 1 == self.max_attempts:
                    raise
            except (requests.RequestException, OSError) as error:
                last_error = error
                if attempt + 1 == self.max_attempts:
                    raise HttpResponseError(f"Naver request failed after {self.max_attempts} attempt(s): {error}") from error
        raise HttpResponseError(f"Naver request failed: {last_error}")

    def _validate(self, response: Any) -> HttpJsonResult:
        status = getattr(response, "status_code", None)
        if type(status) is not int or status < 200 or status >= 300:
            error = HttpResponseError(f"unexpected HTTP status {status}")
            setattr(error, "status_code", status)
            raise error
        headers = getattr(response, "headers", {})
        content_type = str(headers.get("Content-Type", "")).split(";", 1)[0].strip().lower()
        if content_type != "application/json" and not content_type.endswith("+json"):
            raise HttpResponseError(f"unexpected content type {content_type or 'missing'}")
        declared_length = headers.get("Content-Length")
        if declared_length is not None:
            try:
                if int(declared_length) > self.max_response_bytes:
                    raise HttpResponseError("HTTP response size exceeds maximum")
            except ValueError as error:
                raise HttpResponseError("HTTP content length is invalid") from error
        iterator = getattr(response, "iter_content", None)
        if callable(iterator):
            chunks = []
            size = 0
            for chunk in iterator(chunk_size=64 * 1024):
                if not chunk:
                    continue
                if type(chunk) is not bytes:
                    raise HttpResponseError("HTTP response chunks must be bytes")
                size += len(chunk)
                if size > self.max_response_bytes:
                    raise HttpResponseError("HTTP response size exceeds maximum")
                chunks.append(chunk)
            content = b"".join(chunks)
        else:
            content = getattr(response, "content", None)
            if type(content) is not bytes:
                raise HttpResponseError("HTTP response content must be bytes")
            if len(content) > self.max_response_bytes:
                raise HttpResponseError("HTTP response size exceeds maximum")
        try:
            payload = json.loads(content.decode("utf-8"), object_pairs_hook=_unique_object)
        except (UnicodeDecodeError, json.JSONDecodeError, SourceValidationError) as error:
            raise HttpResponseError(f"HTTP response is not valid JSON: {error}") from error
        metadata = {
            "status": status,
            "content_type": content_type,
            "content_length": len(content),
        }
        for source_name, target_name in (("ETag", "etag"), ("Last-Modified", "last_modified")):
            if source_name in headers:
                metadata[target_name] = str(headers[source_name])[:512]
        return HttpJsonResult(payload, MappingProxyType(metadata))


class NaverSourceAdapter:
    KINDS = ("lineup", "preview", "record", "relay")

    def __init__(self, cache: SourceSnapshotCache, client: NaverHttpClient) -> None:
        self.cache = cache
        self.client = client

    def cache_date(self, game_date: date) -> tuple[CachedSnapshot, ...]:
        return self.cache_date_result(game_date).snapshots

    def cache_date_result(self, game_date: date) -> CacheFillResult:
        if type(game_date) is not date:
            raise SourceValidationError("game date must be a date")
        stored: list[CachedSnapshot] = []
        snapshots_available = 0
        cache_hits = 0
        if self.cache.exists("naver", game_date, "_daily", "schedule"):
            schedule = _schedule_from_envelope(self.cache.read("naver", game_date, "_daily", "schedule"))
            snapshots_available += 1
            cache_hits += 1
        else:
            params = {"categoryId": "kbo", "fromDate": game_date.isoformat(), "toDate": game_date.isoformat()}
            result = self.client.get_json(NAVER_BASE_URL, params)
            schedule = normalize_schedule(result.payload)
            snapshot = self.cache.store(source="naver", game_date=game_date, game_id="_daily", kind="schedule", endpoint=NAVER_BASE_URL, params=params, payload=result.payload, http_metadata=result.http_metadata, normalized=schedule)
            stored.append(snapshot)
            snapshots_available += 1
            cache_hits += not snapshot.written

        for game in schedule:
            for kind in self.KINDS:
                if self.cache.exists("naver", game.game_date, game.game_id, kind):
                    snapshots_available += 1
                    cache_hits += 1
                    continue
                endpoint = f"{NAVER_BASE_URL}/{game.source_game_id}/{kind}"
                result = self.client.get_json(endpoint, {})
                if kind == "lineup":
                    normalized: tuple[Any, ...] = normalize_lineup(result.payload, game)
                elif kind == "preview":
                    normalized = (normalize_preview(result.payload, game),)
                elif kind == "record":
                    normalized = (normalize_record(result.payload, game),)
                else:
                    normalized = normalize_relay(result.payload, game) + normalize_relay_pitch_events(result.payload)
                snapshot = self.cache.store(source="naver", game_date=game.game_date, game_id=game.game_id, kind=kind, endpoint=endpoint, params={}, payload=result.payload, http_metadata=result.http_metadata, normalized=normalized)
                stored.append(snapshot)
                snapshots_available += 1
                cache_hits += not snapshot.written
        return CacheFillResult(tuple(stored), snapshots_available, cache_hits)


def normalize_schedule(payload: Any) -> tuple[ScheduleRecord, ...]:
    games = _nested_list(payload, "result", "games")
    if len(games) > 20:
        raise SourceValidationError("schedule game count exceeds maximum")
    result = []
    seen_source: set[str] = set()
    seen_stable: set[str] = set()
    for raw in games:
        row = _mapping(raw, "schedule game")
        source_id = _safe_external_id(row.get("gameId"), "source game ID")
        if source_id in seen_source:
            raise SourceValidationError("duplicate source game ID")
        first_pitch = _parse_naver_schedule_timestamp(row.get("gameDateTime"))
        away = _team(row.get("awayTeamCode"), row.get("awayTeamName"))
        home = _team(row.get("homeTeamCode"), row.get("homeTeamName"))
        if away == home:
            raise SourceValidationError("schedule teams are ambiguous")
        game_id = f"{first_pitch:%Y%m%d}-{away}-{home}"
        if game_id in seen_stable:
            raise SourceValidationError("duplicate stable game ID")
        status_value = row.get("gameStatusCode", row.get("statusCode"))
        status_raw = _text(status_value, "official status").upper()
        statuses = {"BEFORE": "scheduled", "READY": "scheduled", "SCHEDULED": "scheduled", "STARTED": "in_progress", "LIVE": "in_progress", "PLAY": "in_progress", "END": "final", "ENDED": "final", "RESULT": "final", "CANCEL": "cancelled", "CANCELED": "cancelled", "CANCELLED": "cancelled", "POSTPONED": "postponed"}
        if status_raw not in statuses:
            raise SourceValidationError(f"unknown official status: {status_raw}")
        official_status = "cancelled" if row.get("cancel") is True else statuses[status_raw]
        venue_value = row.get("stadium")
        venue = _text(venue_value, "venue") if venue_value is not None else None
        result.append(ScheduleRecord(game_id, source_id, first_pitch.date(), away, home, venue, first_pitch, official_status))
        seen_source.add(source_id)
        seen_stable.add(game_id)
    return tuple(sorted(result, key=lambda item: (item.first_pitch, item.game_id)))


def normalize_lineup(payload: Any, game: ScheduleRecord) -> tuple[LineupPlayer, ...]:
    result_data = payload.get("result") if type(payload) is dict else None
    if type(result_data) is dict and "lineUpData" in result_data:
        if result_data["lineUpData"] is None:
            return ()
        raise SourceValidationError("unsupported non-null result.lineUpData contract")
    rows = _nested_list(payload, "result", "lineups")
    result = []
    seen: set[str] = set()
    for raw in rows:
        row = _mapping(raw, "lineup row")
        source_id = _safe_external_id(row.get("pCode"), "lineup player ID")
        if source_id in seen:
            raise SourceValidationError("duplicate lineup player ID")
        team = _team(row.get("teamCode"))
        _require_game_team(team, game)
        order = row.get("battingOrder")
        if order is not None and (type(order) is not int or not 1 <= order <= 9):
            raise SourceValidationError("batting order must be an integer from 1 to 9")
        hand = row.get("battingHand", row.get("throwingHand"))
        if hand is not None:
            hand = _text(hand, "handedness").upper()
            if hand not in {"L", "R", "S"}:
                raise SourceValidationError("handedness must be L, R, or S")
        starter = row.get("starter")
        if type(starter) is not bool:
            raise SourceValidationError("starter must be boolean")
        result.append(LineupPlayer(game.game_id, source_id, _text(row.get("playerName"), "player name"), team, order, hand, _text(row.get("position"), "position"), starter))
        seen.add(source_id)
    return tuple(result)


def normalize_preview(payload: Any, game: ScheduleRecord) -> PreviewRecord:
    result_data = payload.get("result") if type(payload) is dict else None
    preview_data = result_data.get("previewData") if type(result_data) is dict else None
    if type(preview_data) is dict:
        rows = []
        for side in ("awayStarter", "homeStarter"):
            starter = preview_data.get(side)
            if starter is None:
                continue
            starter = _mapping(starter, f"previewData.{side}")
            player = _mapping(starter.get("playerInfo"), f"previewData.{side}.playerInfo")
            season = _mapping(starter.get("currentSeasonStats"), f"previewData.{side}.currentSeasonStats")
            rows.append({
                "teamCode": season.get("teamCode"),
                "pCode": player.get("pCode"),
                "name": player.get("name"),
                "throwingHand": _hand_from_text(player.get("hitType")),
            })
    else:
        rows = _nested_list(payload, "result", "starters")
    if len(rows) > 2:
        raise SourceValidationError("preview contains more than two starters")
    starters = []
    teams = set()
    for raw in rows:
        row = _mapping(raw, "preview starter")
        team = _team(row.get("teamCode"))
        _require_game_team(team, game)
        if team in teams:
            raise SourceValidationError("duplicate preview starter team")
        hand = row.get("throwingHand")
        if hand is not None:
            hand = _text(hand, "throwing hand").upper()
            if hand not in {"L", "R"}:
                raise SourceValidationError("throwing hand must be L or R")
        starters.append(PreviewStarter(team, _safe_external_id(row.get("pCode"), "starter player ID"), _text(row.get("name"), "starter name"), hand))
        teams.add(team)
    return PreviewRecord(game.game_id, tuple(starters))


def normalize_record(payload: Any, game: ScheduleRecord) -> RecordRecord:
    result_data = payload.get("result") if type(payload) is dict else None
    record_data = result_data.get("recordData") if type(result_data) is dict else None
    if type(record_data) is dict:
        return _normalize_current_record(record_data, game)
    batting_rows = _nested_list(payload, "result", "teamBatting")
    pitcher_rows = _nested_list(payload, "result", "pitchers")
    if len(batting_rows) != 2:
        raise SourceValidationError("record must contain two team batting rows")
    if not pitcher_rows:
        raise SourceValidationError("record pitchers must not be empty")
    batting = []
    batting_teams = set()
    for raw in batting_rows:
        row = _mapping(raw, "team batting row")
        team = _team(row.get("teamCode"))
        _require_game_team(team, game)
        if team in batting_teams:
            raise SourceValidationError("duplicate team batting row")
        batting.append(TeamBattingLine(team, _nonnegative_int(row.get("runs"), "runs"), _nonnegative_int(row.get("hits"), "hits"), _nonnegative_int(row.get("walks"), "walks"), _nonnegative_int(row.get("homeRuns"), "home runs")))
        batting_teams.add(team)
    pitchers = []
    seen = set()
    for raw in pitcher_rows:
        row = _mapping(raw, "pitcher appearance")
        source_id = _safe_external_id(row.get("pCode"), "pitcher player ID")
        if source_id in seen:
            raise SourceValidationError("duplicate pitcher appearance")
        team = _team(row.get("teamCode"))
        _require_game_team(team, game)
        starter = row.get("starter")
        if type(starter) is not bool:
            raise SourceValidationError("pitcher starter must be boolean")
        pitchers.append(PitcherAppearance(team, source_id, _text(row.get("name"), "pitcher name"), starter, _nonnegative_int(row.get("outs"), "pitcher outs"), _nonnegative_int(row.get("runs"), "pitcher runs")))
        seen.add(source_id)
    return RecordRecord(game.game_id, tuple(batting), tuple(pitchers))


def normalize_relay(payload: Any, game: ScheduleRecord) -> tuple[RelayEvent, ...]:
    current_rows = _current_relay_options(payload)
    if current_rows is not None:
        result = []
        identity_counts: dict[str, int] = defaultdict(int)
        for source_game_id, relay, option in current_rows:
            inning = _positive_int(relay.get("inn"), "inning", maximum=30)
            half = _current_half(relay.get("homeOrAway"))
            sequence = _integer_text(option.get("seqno"), "relay sequence", minimum=0, maximum=1_000_000)
            base_event_id = f"{inning}-{half}-{sequence}"
            identity_counts[base_event_id] += 1
            event_id = _safe_external_id(
                base_event_id if identity_counts[base_event_id] == 1 else f"{base_event_id}-{identity_counts[base_event_id]}",
                "relay event ID",
            )
            state = _mapping(option.get("currentGameState"), "relay currentGameState")
            outs = _integer_text(state.get("out"), "relay outs", minimum=0, maximum=3)
            result.append(RelayEvent(
                game.game_id,
                event_id,
                inning,
                half,
                outs,
                tuple(_occupied(state.get(name), f"relay {name}") for name in ("base1", "base2", "base3")),
                _text(option.get("text", ""), "relay description", allow_empty=True),
            ))
        return tuple(result)
    rows = _nested_list(payload, "result", "events")
    result = []
    seen = set()
    for raw in rows:
        row = _mapping(raw, "relay event")
        event_id = _safe_external_id(row.get("eventId"), "relay event ID")
        if event_id in seen:
            raise SourceValidationError("duplicate relay event ID")
        inning = _positive_int(row.get("inning"), "inning", maximum=30)
        half = _half(row.get("half"))
        outs = row.get("outs")
        if outs is not None and (type(outs) is not int or not 0 <= outs <= 2):
            raise SourceValidationError("relay outs must be 0, 1, or 2")
        bases_raw = row.get("bases", {})
        if type(bases_raw) is not dict:
            raise SourceValidationError("relay bases must be an object")
        bases = tuple(_optional_bool(bases_raw.get(name), f"base {name}") for name in ("first", "second", "third"))
        result.append(RelayEvent(game.game_id, event_id, inning, half, outs, bases, _text(row.get("description", ""), "relay description", allow_empty=True)))
        seen.add(event_id)
    return tuple(result)


def normalize_relay_pitch_events(payload: Any) -> tuple[PitchEvent, ...]:
    current_rows = _current_relay_options(payload)
    if current_rows is not None:
        result = []
        identity_counts: dict[str, int] = defaultdict(int)
        result_names = {"스트라이크": "strike", "볼": "ball", "헛스윙": "swinging_strike", "파울": "foul", "타격": "in_play"}
        for source_game_id, relay, option in current_rows:
            if not any(key in option for key in ("pitchResult", "stuff", "speed", "ptsPitchId")):
                continue
            inning = _positive_int(relay.get("inn"), "inning", maximum=30)
            half = _current_half(relay.get("homeOrAway"))
            sequence = _integer_text(option.get("seqno"), "pitch sequence", minimum=0, maximum=1_000_000)
            base_event_id = f"{inning}-{half}-{sequence}"
            identity_counts[base_event_id] += 1
            event_id = _safe_external_id(
                base_event_id if identity_counts[base_event_id] == 1 else f"{base_event_id}-{identity_counts[base_event_id]}",
                "pitch event ID",
            )
            state = _mapping(option.get("currentGameState"), "pitch currentGameState")
            velocity = _source_velocity(option.get("speed"))
            pitch_type = option.get("stuff")
            if pitch_type is not None:
                if type(pitch_type) is not str:
                    raise SourceValidationError("pitch type must be text when present")
                pitch_type = _text(pitch_type, "pitch type") if pitch_type.strip() else None
            result_value = option.get("pitchResult")
            raw_result = _text(result_value, "pitch result") if result_value is not None else "unknown"
            normalized_result = result_names.get(raw_result, raw_result.casefold())
            timestamp_value = option.get("ptsPitchId")
            pitch_timestamp = _pitch_id_timestamp(timestamp_value) if timestamp_value is not None else None
            result.append(PitchEvent(
                event_id,
                _safe_external_id(source_game_id, "source game ID"),
                inning,
                half,
                _integer_text(state.get("out"), "pitch event outs", minimum=0, maximum=3),
                _safe_external_id(state.get("batter"), "batter ID"),
                _safe_external_id(state.get("pitcher"), "pitcher ID"),
                pitch_type,
                velocity,
                _velocity_band(velocity) if velocity is not None else None,
                normalized_result,
                pitch_timestamp,
            ))
        return tuple(result)
    rows = _nested_list(payload, "result", "events")
    result = []
    seen = set()
    for raw in rows:
        row = _mapping(raw, "relay pitch event")
        if not any(key in row for key in ("batterPCode", "pitcherPCode", "pitchType", "velocity", "timestamp")):
            continue
        event_id = _safe_external_id(row.get("eventId"), "pitch event ID")
        if event_id in seen:
            raise SourceValidationError("duplicate pitch event ID")
        velocity = row.get("velocity")
        if velocity is not None:
            if type(velocity) not in (int, float) or type(velocity) is bool or not math.isfinite(float(velocity)) or not 50 <= float(velocity) <= 180:
                raise SourceValidationError("pitch velocity is out of bounds")
            velocity = float(velocity)
        pitch_type = row.get("pitchType")
        if pitch_type is not None:
            pitch_type = _text(pitch_type, "pitch type")
        band = row.get("velocityBand")
        if band is not None:
            band = _text(band, "velocity band")
        outs = row.get("outs")
        if outs is not None and (type(outs) is not int or not 0 <= outs <= 2):
            raise SourceValidationError("pitch event outs must be 0, 1, or 2")
        result.append(PitchEvent(
            event_id,
            _safe_external_id(row.get("gameId"), "source game ID"),
            _positive_int(row.get("inning"), "inning", maximum=30),
            _half(row.get("half")),
            outs,
            _safe_external_id(row.get("batterPCode"), "batter ID"),
            _safe_external_id(row.get("pitcherPCode"), "pitcher ID"),
            pitch_type,
            velocity,
            band,
            _text(row.get("result"), "pitch result").lower(),
            _parse_timestamp(row.get("timestamp"), require_kst=True),
        ))
        seen.add(event_id)
    return tuple(result)


def reconstruct_historical_responses(events: Iterable[PitchEvent], batter_id: str, target_first_pitch: datetime) -> HistoricalResponseReconstruction:
    batter_id = _safe_external_id(batter_id, "batter ID")
    target = _kst(target_first_pitch, "target first pitch")
    event_rows = tuple(events)
    if any(type(event) is not PitchEvent for event in event_rows):
        raise SourceValidationError("historical reconstruction requires PitchEvent rows")
    terminal = tuple(event for event in event_rows if event.batter_id == batter_id and event.result in _FINAL_RESULTS)
    if any(event.event_at is None for event in terminal):
        hashes = tuple(sorted(canonical_json_hash(event.canonical_data()) for event in terminal))
        known_times = sorted(event.event_at for event in terminal if event.event_at is not None)
        coverage = ReconstructionCoverage(len(terminal), known_times[0] if known_times else None, known_times[-1] if known_times else None, target)
        return HistoricalResponseReconstruction(False, batter_id, (), (), coverage, hashes, "relay_pitch_timestamp_missing")
    relevant = sorted((event for event in terminal if event.event_at is not None and event.event_at < target), key=lambda item: (item.event_at, item.source_game_id, item.source_event_id))
    coverage = ReconstructionCoverage(len(relevant), relevant[0].event_at if relevant else None, relevant[-1].event_at if relevant else None, target)
    hashes = tuple(sorted(canonical_json_hash(event.canonical_data()) for event in relevant))
    if not relevant:
        return HistoricalResponseReconstruction(False, batter_id, (), (), coverage, (), "no_prior_relay_pitch_events")
    if any(event.pitch_type is None or event.velocity is None for event in relevant):
        return HistoricalResponseReconstruction(False, batter_id, (), (), coverage, hashes, "relay_pitch_metadata_missing")
    pitch_counts: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    velocity_counts: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for event in relevant:
        assert event.pitch_type is not None and event.velocity is not None
        band = event.velocity_band or _velocity_band(event.velocity)
        hit = int(event.result in _HIT_RESULTS)
        pitch_counts[event.pitch_type][0] += 1
        pitch_counts[event.pitch_type][1] += hit
        velocity_counts[band][0] += 1
        velocity_counts[band][1] += hit
    pitch_stats = tuple(ResponseStat(label, count, hits / count) for label, (count, hits) in sorted(pitch_counts.items()))
    velocity_stats = tuple(ResponseStat(label, count, hits / count) for label, (count, hits) in sorted(velocity_counts.items()))
    return HistoricalResponseReconstruction(True, batter_id, pitch_stats, velocity_stats, coverage, hashes, None)


class LocalCacheAdapter:
    TIMESTAMP_PATHS = (
        ("metadata", "fetched_at"),
        ("metadata", "generated_at"),
        ("fetched_at",),
        ("generated_at",),
        ("captured_at",),
        ("timestamp",),
    )

    def inspect_file(self, path: str | os.PathLike[str], *, target_first_pitch: datetime, source_kind: str, priority: int, naive_timezone: ZoneInfo | None = None) -> SourceEvidence:
        source_path = Path(path)
        data_bytes = _read_bounded_bytes(source_path, MAX_LOCAL_FILE_BYTES)
        raw_hash = "sha256:" + hashlib.sha256(data_bytes).hexdigest()
        try:
            payload = json.loads(data_bytes.decode("utf-8"), object_pairs_hook=_unique_object)
        except (UnicodeDecodeError, json.JSONDecodeError, SourceValidationError) as error:
            raise SourceValidationError(f"local cache file is not valid JSON: {source_path}: {error}") from error
        normalized_hash = canonical_json_hash(payload)
        timestamp_value = _first_nested(payload, self.TIMESTAMP_PATHS)
        flags: list[str] = []
        embedded = None
        available = True
        if timestamp_value is None:
            available = False
            flags.append("timestamp_missing")
        else:
            try:
                embedded = _parse_timestamp(timestamp_value, require_kst=False)
                if embedded.tzinfo is None or embedded.utcoffset() is None:
                    if naive_timezone is None:
                        available = False
                        flags.append("timestamp_naive")
                    else:
                        embedded = embedded.replace(tzinfo=naive_timezone)
                if embedded is not None and embedded.tzinfo is not None and embedded >= _kst(target_first_pitch, "target first pitch"):
                    available = False
                    flags.append("timestamp_not_pregame")
            except SourceValidationError:
                available = False
                flags.append("timestamp_invalid")
        return SourceEvidence(_component(source_kind, "source kind"), raw_hash, normalized_hash, source_path, embedded, _nonnegative_int(priority, "priority"), available, tuple(flags))


def merge_source_evidence(evidence: Iterable[SourceEvidence]) -> MergedSourceEvidence:
    rows = tuple(evidence)
    if not rows:
        raise SourceValidationError("source evidence must not be empty")
    ordered = tuple(sorted(rows, key=lambda item: (-item.priority, item.source_kind, item.raw_hash)))
    flags = set(flag for row in ordered for flag in row.flags)
    if len({row.normalized_hash for row in ordered if row.available}) > 1:
        flags.add("source_disagreement")
    selected = next((row for row in ordered if row.available), ordered[0])
    return MergedSourceEvidence(selected, ordered, tuple(sorted(flags)))


def inventory_session(
    path: str | os.PathLike[str],
    *,
    start: date,
    end: date,
    candidate_terms: Mapping[str, Sequence[str | Sequence[str]]],
    max_line_bytes: int = MAX_SESSION_LINE_BYTES,
) -> SessionInventory:
    _validate_date_range(start, end)
    if type(max_line_bytes) is not int or not 128 <= max_line_bytes <= 16 * 1024 * 1024:
        raise SourceValidationError("session per-line limit is out of bounds")
    normalized_terms = {
        game_id: _candidate_term_groups(terms)
        for game_id, terms in candidate_terms.items()
    }
    locations: dict[str, dict[tuple[str, str], SessionMessageLocation]] = {game_id: {} for game_id in normalized_terms}
    first: datetime | None = None
    last: datetime | None = None
    skipped = 0
    malformed = 0
    offset = 0
    line_number = 0
    with Path(path).open("rb") as session:
        while True:
            line = session.readline(max_line_bytes + 1)
            if not line:
                break
            line_number += 1
            start_offset = offset
            offset += len(line)
            if len(line) > max_line_bytes and not line.endswith(b"\n"):
                while True:
                    remainder = session.readline(max_line_bytes + 1)
                    offset += len(remainder)
                    if not remainder or remainder.endswith(b"\n"):
                        break
                skipped += 1
                continue
            if len(line) > max_line_bytes:
                skipped += 1
                continue
            try:
                record = json.loads(line.decode("utf-8"), object_pairs_hook=_unique_object)
            except (UnicodeDecodeError, json.JSONDecodeError, SourceValidationError):
                malformed += 1
                continue
            if type(record) is not dict:
                continue
            timestamp_raw = record.get("timestamp")
            try:
                timestamp = _parse_timestamp(timestamp_raw, require_kst=False).astimezone(KST)
            except SourceValidationError:
                continue
            first = timestamp if first is None or timestamp < first else first
            last = timestamp if last is None or timestamp > last else last
            message = _session_message(record)
            if message is None:
                continue
            record_type, role, text = message
            if role not in {"user", "assistant"}:
                continue
            for game_id, term_groups in normalized_terms.items():
                if not any(all(term in text for term in group) for group in term_groups):
                    continue
                key = (role, hashlib.sha256(text.encode("utf-8")).hexdigest())
                location = SessionMessageLocation(timestamp, role, record_type, line_number, start_offset)
                previous = locations[game_id].get(key)
                if previous is None or _message_preference(record_type) < _message_preference(previous.record_type):
                    locations[game_id][key] = location
                if sum(map(len, locations.values())) > MAX_SESSION_MESSAGES:
                    raise SourceValidationError("session candidate message count exceeds maximum")
    if first is None or last is None:
        raise SourceValidationError("session contains no parseable timestamps")
    window_start = datetime.combine(start, time.min, tzinfo=KST)
    window_end = datetime.combine(end + timedelta(days=1), time.min, tzinfo=KST)
    frozen_locations = MappingProxyType({game_id: tuple(sorted(rows.values(), key=lambda item: (item.timestamp, item.line_number))) for game_id, rows in sorted(locations.items())})
    return SessionInventory(first, last, first <= window_start and last >= window_end, frozen_locations, skipped, malformed)


def read_approved_exclusions(path: str | os.PathLike[str], known_game_ids: set[str] | frozenset[str]) -> frozenset[str]:
    raw = _read_bounded_json(Path(path), 1024 * 1024)
    if type(raw) is not dict or set(raw) != {"schema_version", "reviewed_exclusions"} or raw.get("schema_version") != 1 or type(raw.get("schema_version")) is not int:
        raise ApprovedExclusionsError("approved exclusions must use strict schema_version 1")
    rows = raw["reviewed_exclusions"]
    if type(rows) is not list or len(rows) > 10_000:
        raise ApprovedExclusionsError("reviewed_exclusions must be a bounded list")
    result = set()
    expected = {"game_id", "reason", "reviewer", "reviewed_on"}
    for raw_row in rows:
        if type(raw_row) is not dict or set(raw_row) != expected:
            raise ApprovedExclusionsError("reviewed exclusion has invalid fields")
        game_id = raw_row.get("game_id")
        if type(game_id) is not str or not _GAME_ID.fullmatch(game_id) or any(mark in game_id for mark in ("*", "?", "..")):
            raise ApprovedExclusionsError("reviewed exclusion game_id must be one exact stable game ID")
        if game_id not in known_game_ids:
            raise ApprovedExclusionsError(f"reviewed exclusion references unknown game ID: {game_id}")
        if game_id in result:
            raise ApprovedExclusionsError(f"duplicate reviewed exclusion: {game_id}")
        try:
            _text(raw_row.get("reason"), "reviewed exclusion reason")
            _text(raw_row.get("reviewer"), "reviewed exclusion reviewer")
        except SourceValidationError as error:
            raise ApprovedExclusionsError(str(error)) from error
        reviewed_on = raw_row.get("reviewed_on")
        if type(reviewed_on) is not str:
            raise ApprovedExclusionsError("reviewed_on must be an ISO date")
        try:
            date.fromisoformat(reviewed_on)
        except ValueError as error:
            raise ApprovedExclusionsError("reviewed_on must be an ISO date") from error
        result.add(game_id)
    return frozenset(result)


class SourcePreflight:
    SOURCE_KINDS = ("schedule", "session", "lineup", "visual_baseball", "batting_cycle", "bullpen", "defense_catcher", "park_weather", "market", "box_score", "play_by_play")
    OPTIONAL_KINDS = ("lineup", "visual_baseball", "batting_cycle", "bullpen", "defense_catcher", "park_weather", "market")

    def __init__(self, source_cache: SourceSnapshotCache, *, primary_cache: str | os.PathLike[str], lineup_root: str | os.PathLike[str]) -> None:
        self.source_cache = source_cache
        self.primary_cache = Path(primary_cache)
        self.lineup_root = Path(lineup_root)
        self.local = LocalCacheAdapter()

    def run(self, *, start: date, end: date, session_path: str | os.PathLike[str], approved_exclusions_path: str | os.PathLike[str]) -> dict[str, Any]:
        _validate_date_range(start, end)
        games: list[ScheduleRecord] = []
        global_flags = []
        for day in _dates(start, end):
            if not self.source_cache.exists("naver", day, "_daily", "schedule"):
                global_flags.append(f"schedule_cache_missing:{day.isoformat()}")
                continue
            games.extend(_schedule_from_envelope(self.source_cache.read("naver", day, "_daily", "schedule")))
        games = sorted({game.game_id: game for game in games}.values(), key=lambda item: (item.first_pitch, item.game_id))
        if not games:
            global_flags.append("no_candidate_games")
        terms = {game.game_id: _game_message_terms(game) for game in games}
        session = inventory_session(session_path, start=start, end=end, candidate_terms=terms)
        if not session.audit_window_covered:
            global_flags.append("session_window_incomplete")
        exclusions = read_approved_exclusions(approved_exclusions_path, set(terms))
        rows = []
        for game in games:
            source_status = {kind: False for kind in self.SOURCE_KINDS}
            local_evidence = {
                kind: self._local_evidence(game, kind)
                for kind in (*self.OPTIONAL_KINDS, "box_score")
            }
            source_status["schedule"] = True
            messages = tuple(location for location in session.candidate_messages[game.game_id] if location.timestamp < game.first_pitch)
            source_status["session"] = bool(messages)
            source_status["lineup"] = self._source_snapshot_pregame(game, "lineup") or any(item.available for item in local_evidence["lineup"])
            for kind in ("visual_baseball", "batting_cycle", "bullpen", "defense_catcher", "park_weather", "market"):
                source_status[kind] = any(item.available for item in local_evidence[kind])
            source_status["box_score"] = self.source_cache.exists("naver", game.game_date, game.game_id, "record")
            source_status["play_by_play"] = self.source_cache.exists("naver", game.game_date, game.game_id, "relay")
            missing_required = []
            if not source_status["schedule"]:
                missing_required.append("schedule")
            if not (source_status["box_score"] or source_status["play_by_play"]):
                missing_required.append("official_postgame")
            if not source_status["session"]:
                missing_required.append("timestamped_pregame_claim")
            missing_optional = sorted(kind for kind in self.OPTIONAL_KINDS if not source_status[kind])
            flags = [f"optional_source_missing:{kind}" for kind in missing_optional]
            flags.extend(
                f"{kind}:{flag}"
                for kind, evidence_rows in local_evidence.items()
                for evidence in evidence_rows
                for flag in evidence.flags
            )
            if session.candidate_messages[game.game_id] and not messages:
                flags.append("candidate_message_not_pregame")
            excluded = game.game_id in exclusions
            rows.append({
                "game_id": game.game_id,
                "source_game_id": game.source_game_id,
                "first_pitch": game.first_pitch.isoformat(),
                "sources": source_status,
                "source_evidence": {
                    kind: [_jsonable(evidence) for evidence in evidence_rows]
                    for kind, evidence_rows in sorted(local_evidence.items())
                },
                "missing_required": missing_required,
                "missing_optional": missing_optional,
                "data_quality_flags": sorted(flags),
                "pregame_message_locations": [_jsonable(location) for location in messages],
                "approved_exclusion": excluded,
                "ready": not missing_required or excluded,
            })
        ready = bool(rows) and not global_flags and all(row["ready"] for row in rows)
        # Reviewed game exclusions do not waive a globally incomplete/partial session.
        if global_flags:
            ready = False
        return {
            "schema_version": 1,
            "audit_window": {"start": start.isoformat(), "end": end.isoformat()},
            "ready": ready,
            "candidate_game_count": len(rows),
            "excluded_game_count": sum(bool(row["approved_exclusion"]) for row in rows),
            "session": {
                "first_timestamp": session.first_timestamp.isoformat(),
                "last_timestamp": session.last_timestamp.isoformat(),
                "audit_window_covered": session.audit_window_covered,
                "skipped_oversized_lines": session.skipped_oversized_lines,
                "malformed_lines": session.malformed_lines,
            },
            "global_data_quality_flags": sorted(set(global_flags)),
            "games": rows,
        }

    def _source_snapshot_pregame(self, game: ScheduleRecord, kind: str) -> bool:
        if not self.source_cache.exists("naver", game.game_date, game.game_id, kind):
            return False
        return self.source_cache.read("naver", game.game_date, game.game_id, kind).fetched_at < game.first_pitch

    def _local_evidence(self, game: ScheduleRecord, kind: str) -> tuple[SourceEvidence, ...]:
        candidates: list[tuple[Path, ZoneInfo | None]] = []
        day = game.game_date.isoformat()
        if kind == "market":
            candidates.append((self.primary_cache / "market-lines" / f"{day}.json", None))
        elif kind == "lineup":
            candidates.append((self.lineup_root / "state" / f"{day}.json", ZoneInfo("Asia/Seoul")))
            candidates.extend((path, None) for path in sorted(self.primary_cache.glob(f"naver_lineups_{day}*.json"))[:100])
            candidates.extend((path, None) for path in sorted(self.primary_cache.glob(f"kbo_{day}_*analysis_data.json"))[:100])
        elif kind == "visual_baseball":
            base = self.primary_cache / "visualbaseball" / day
            if base.is_dir():
                candidates.extend((path, None) for path in sorted(base.rglob("*.json"))[:100])
        elif kind == "batting_cycle":
            for directory in ("batting-cycle", "batting_cycle"):
                candidates.append((self.primary_cache / directory / f"{day}.json", None))
            candidates.extend((path, None) for path in sorted(self.primary_cache.glob(f"team_batting_cycle_{day}*.json"))[:100])
        elif kind == "bullpen":
            candidates.extend((path, None) for path in sorted(self.primary_cache.glob(f"*bullpen*{day}*.json"))[:100])
        elif kind == "defense_catcher":
            candidates.extend((path, None) for path in sorted(self.primary_cache.glob(f"*defense*{day}*.json"))[:100])
            candidates.extend((path, None) for path in sorted(self.primary_cache.glob(f"*catcher*{day}*.json"))[:100])
        elif kind == "park_weather":
            candidates.extend((path, None) for path in sorted(self.primary_cache.glob(f"*park*{day}*.json"))[:100])
            candidates.extend((path, None) for path in sorted(self.primary_cache.glob(f"*weather*{day}*.json"))[:100])
        elif kind == "box_score":
            candidates.extend((path, None) for path in sorted(self.primary_cache.glob(f"naver_records*{day}*.json"))[:100])
        evidence_rows = []
        seen_paths = set()
        for path, naive_zone in candidates:
            if not path.is_file() or path in seen_paths:
                continue
            seen_paths.add(path)
            try:
                evidence_rows.append(self.local.inspect_file(path, target_first_pitch=game.first_pitch, source_kind=kind, priority=SOURCE_PRIORITY.get(kind, 0), naive_timezone=naive_zone))
            except (OSError, SourceError):
                continue
        return tuple(sorted(evidence_rows, key=lambda item: (-item.priority, str(item.source_path))))


def write_inventory(path: str | os.PathLike[str], report: Mapping[str, Any]) -> None:
    destination = Path(path)
    data = _canonical_bytes(report) + b"\n"
    if destination.exists() and _read_bounded_bytes(destination, MAX_SNAPSHOT_BYTES) == data:
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{destination.name}.", dir=destination.parent)
    try:
        with os.fdopen(fd, "wb") as target:
            target.write(data)
            target.flush()
            os.fsync(target.fileno())
        os.replace(temp_name, destination)
        _fsync_dir(destination.parent)
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass


def _schedule_from_envelope(envelope: RawEnvelope) -> tuple[ScheduleRecord, ...]:
    rows = []
    for raw in envelope.normalized:
        if not isinstance(raw, Mapping):
            raise SourceCacheError("cached schedule normalized row must be an object")
        try:
            rows.append(ScheduleRecord(
                game_id=_text(raw.get("game_id"), "game ID"),
                source_game_id=_safe_external_id(raw.get("source_game_id"), "source game ID"),
                game_date=date.fromisoformat(_text(raw.get("game_date"), "game date")),
                away_team_id=_team(raw.get("away_team_id")),
                home_team_id=_team(raw.get("home_team_id")),
                venue=_text(raw.get("venue"), "venue") if raw.get("venue") is not None else None,
                first_pitch=_parse_timestamp(raw.get("first_pitch"), require_kst=True),
                official_status=_text(raw.get("official_status"), "official status"),
            ))
        except (ValueError, SourceValidationError) as error:
            raise SourceCacheError(f"cached schedule row is invalid: {error}") from error
    return tuple(rows)


def _normalize_current_record(record_data: dict[str, Any], game: ScheduleRecord) -> RecordRecord:
    game_info = _mapping(record_data.get("gameInfo"), "recordData.gameInfo")
    away = _team(game_info.get("aCode"))
    home = _team(game_info.get("hCode"))
    if (away, home) != (game.away_team_id, game.home_team_id):
        raise SourceValidationError("recordData teams do not match schedule")
    pitching_totals = _mapping(record_data.get("teamPitchingBoxscore"), "recordData.teamPitchingBoxscore")
    # Each team's pitching total describes the opponent's batting production.
    home_pitching = _mapping(pitching_totals.get("home"), "home pitching total")
    away_pitching = _mapping(pitching_totals.get("away"), "away pitching total")
    batting = (
        TeamBattingLine(away, _nonnegative_int(home_pitching.get("r"), "away runs"), _nonnegative_int(home_pitching.get("hit"), "away hits"), _nonnegative_int(home_pitching.get("bbhp"), "away walks/HBP"), _nonnegative_int(home_pitching.get("hr"), "away home runs")),
        TeamBattingLine(home, _nonnegative_int(away_pitching.get("r"), "home runs"), _nonnegative_int(away_pitching.get("hit"), "home hits"), _nonnegative_int(away_pitching.get("bbhp"), "home walks/HBP"), _nonnegative_int(away_pitching.get("hr"), "home home runs")),
    )
    boxes = _mapping(record_data.get("pitchersBoxscore"), "recordData.pitchersBoxscore")
    appearances = []
    seen = set()
    for side, team in (("away", away), ("home", home)):
        rows = boxes.get(side)
        if type(rows) is not list or not rows:
            raise SourceValidationError(f"recordData {side} pitcher list must not be empty")
        for index, raw in enumerate(rows):
            row = _mapping(raw, f"recordData {side} pitcher")
            source_id = _safe_external_id(row.get("pcode"), "pitcher player ID")
            if source_id in seen:
                raise SourceValidationError("duplicate pitcher appearance")
            appearances.append(PitcherAppearance(
                team,
                source_id,
                _text(row.get("name"), "pitcher name"),
                index == 0,
                _baseball_innings_to_outs(row.get("inn")),
                _nonnegative_int(row.get("r"), "pitcher runs"),
            ))
            seen.add(source_id)
    return RecordRecord(game.game_id, batting, tuple(appearances))


def _current_relay_options(payload: Any) -> list[tuple[str, dict[str, Any], dict[str, Any]]] | None:
    result_data = payload.get("result") if type(payload) is dict else None
    relay_data = result_data.get("textRelayData") if type(result_data) is dict else None
    if relay_data is None:
        return None
    relay_data = _mapping(relay_data, "result.textRelayData")
    source_game_id = _safe_external_id(relay_data.get("gameId"), "source game ID")
    relay_rows = relay_data.get("textRelays")
    if type(relay_rows) is not list or len(relay_rows) > MAX_ROWS:
        raise SourceValidationError("textRelayData.textRelays must be a bounded list")
    flattened = []
    for raw_relay in relay_rows:
        relay = _mapping(raw_relay, "text relay")
        options = relay.get("textOptions")
        if type(options) is not list:
            raise SourceValidationError("text relay options must be a list")
        for raw_option in options:
            flattened.append((source_game_id, relay, _mapping(raw_option, "text relay option")))
            if len(flattened) > MAX_ROWS:
                raise SourceValidationError("flattened text relay count exceeds maximum")
    return flattened


def _baseball_innings_to_outs(value: Any) -> int:
    if type(value) is int:
        return _nonnegative_int(value, "pitcher innings") * 3
    if type(value) is not str or len(value) > 16:
        raise SourceValidationError("pitcher innings has invalid format")
    cleaned = " ".join(value.split())
    fractions = {"⅓": 1, "⅔": 2}
    for symbol, fraction_outs in fractions.items():
        if cleaned.endswith(symbol):
            whole = cleaned[:-1].strip() or "0"
            if not whole.isdigit():
                raise SourceValidationError("pitcher innings has invalid format")
            return int(whole) * 3 + fraction_outs
    if re.fullmatch(r"\d+\.[012]", cleaned):
        whole, fraction = cleaned.split(".")
        return int(whole) * 3 + int(fraction)
    if cleaned.isdigit():
        return int(cleaned) * 3
    raise SourceValidationError("pitcher innings has invalid format")


def _hand_from_text(value: Any) -> str | None:
    if value is None:
        return None
    text = _text(value, "handedness descriptor")
    if text.startswith("좌"):
        return "L"
    if text.startswith("우"):
        return "R"
    raise SourceValidationError("handedness descriptor is ambiguous")


def _integer_text(value: Any, label: str, *, minimum: int, maximum: int) -> int:
    if type(value) is int:
        parsed = value
    elif type(value) is str and value.isdigit():
        parsed = int(value)
    else:
        raise SourceValidationError(f"{label} must be an integer")
    if not minimum <= parsed <= maximum:
        raise SourceValidationError(f"{label} is out of bounds")
    return parsed


def _occupied(value: Any, label: str) -> bool:
    if type(value) is int:
        return value != 0
    if type(value) is str and value.isdigit():
        return int(value) != 0
    raise SourceValidationError(f"{label} has invalid runner state")


def _current_half(value: Any) -> str:
    if value in ("1", 1):
        return "top"
    if value in ("0", 0):
        return "bottom"
    raise SourceValidationError("current relay homeOrAway must be 0 or 1")


def _pitch_id_timestamp(value: Any) -> datetime:
    pitch_id = _text(value, "pitch timestamp ID")
    match = re.fullmatch(r"(?P<date>\d{6})_(?P<time>\d{6})(?:_.*)?", pitch_id)
    if match is None:
        raise SourceValidationError("pitch timestamp ID has invalid format")
    try:
        parsed = datetime.strptime(match["date"] + match["time"], "%y%m%d%H%M%S")
    except ValueError as error:
        raise SourceValidationError("pitch timestamp ID has invalid date/time") from error
    return parsed.replace(tzinfo=ZoneInfo("Asia/Seoul"))


def _component(value: Any, label: str) -> str:
    if value == "_daily" and label == "game_id":
        return value
    if type(value) is not str or not _SAFE_COMPONENT.fullmatch(value) or value in {".", ".."} or "/" in value or "\\" in value:
        raise UnsafeSourcePathError(f"unsafe {label} path component")
    return value


def _canonical_bytes(value: Any) -> bytes:
    try:
        return json.dumps(_jsonable(value), ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, RecursionError) as error:
        raise SourceValidationError(f"value is not bounded canonical JSON: {error}") from error


def _jsonable(value: Any) -> Any:
    if is_dataclass(value) and not isinstance(value, type):
        return {field.name: _jsonable(getattr(value, field.name)) for field in fields(value)}
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if type(value) is datetime:
        return value.isoformat()
    if type(value) is date:
        return value.isoformat()
    if isinstance(value, Path):
        return str(value)
    if value is None or type(value) in (str, bool, int, float):
        return value
    raise SourceValidationError(f"unsupported JSON value: {type(value).__name__}")


def _freeze_json(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({key: _freeze_json(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(_freeze_json(item) for item in value)
    return value


def _publish_create_once(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as target:
            target.write(data)
            target.flush()
            os.fsync(target.fileno())
        try:
            os.link(temp_name, path)
        except FileExistsError:
            raise SourceCacheError(f"snapshot appeared concurrently: {path}") from None
        _fsync_dir(path.parent)
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _read_bounded_bytes(path: Path, maximum: int) -> bytes:
    try:
        with path.open("rb") as source:
            raw = source.read(maximum + 1)
    except OSError as error:
        raise SourceCacheError(f"cannot read source file {path}: {error}") from error
    if len(raw) > maximum:
        raise SourceValidationError(f"source file exceeds {maximum} byte limit: {path}")
    return raw


def _read_bounded_json(path: Path, maximum: int) -> Any:
    raw = _read_bounded_bytes(path, maximum)
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
    except (UnicodeDecodeError, json.JSONDecodeError, SourceValidationError) as error:
        raise SourceValidationError(f"invalid JSON file {path}: {error}") from error


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise SourceValidationError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _bounded_http_metadata(value: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise SourceValidationError("HTTP metadata must be a mapping")
    allowed = ("status", "content_type", "content_length", "etag", "last_modified", "request_id")
    result = {}
    for key in allowed:
        if key not in value:
            continue
        item = value[key]
        if type(item) is str:
            item = item[:512]
        elif type(item) is not int:
            raise SourceValidationError(f"HTTP metadata {key} has invalid type")
        result[key] = item
    return result


def _nested_list(payload: Any, outer: str, inner: str) -> list[Any]:
    if type(payload) is not dict or type(payload.get(outer)) is not dict or type(payload[outer].get(inner)) is not list:
        raise SourceValidationError(f"payload must contain {outer}.{inner} list")
    rows = payload[outer][inner]
    if len(rows) > MAX_ROWS:
        raise SourceValidationError(f"{outer}.{inner} exceeds row limit")
    return rows


def _mapping(value: Any, label: str) -> dict[str, Any]:
    if type(value) is not dict:
        raise SourceValidationError(f"{label} must be an object")
    return value


def _text(value: Any, label: str, *, allow_empty: bool = False) -> str:
    if type(value) is not str or len(value) > MAX_TEXT or any(ord(char) < 32 and char not in "\t\n\r" for char in value):
        raise SourceValidationError(f"{label} must be bounded text")
    cleaned = " ".join(value.split())
    if not cleaned and not allow_empty:
        raise SourceValidationError(f"{label} must not be blank")
    return cleaned


def _safe_external_id(value: Any, label: str) -> str:
    text = _text(value, label)
    if len(text) > 256 or any(char in text for char in ("/", "\\", "\x00")):
        raise SourceValidationError(f"{label} is unsafe")
    return text


def _team(*values: Any) -> str:
    recognized = set()
    for value in values:
        if value is None:
            continue
        key = _text(value, "team").upper()
        if key not in TEAM_ALIASES:
            raise SourceValidationError("team is unknown or ambiguous")
        recognized.add(TEAM_ALIASES[key])
    if len(recognized) != 1:
        raise SourceValidationError("team is unknown or ambiguous")
    return recognized.pop()


def _require_game_team(team: str, game: ScheduleRecord) -> None:
    if team not in {game.away_team_id, game.home_team_id}:
        raise SourceValidationError("team is not scheduled in this game")


def _parse_timestamp(value: Any, *, require_kst: bool) -> datetime:
    if type(value) is not str or len(value) > 64:
        raise SourceValidationError("timestamp must be bounded ISO text")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise SourceValidationError("timestamp must be valid ISO-8601") from error
    if require_kst:
        return _kst(parsed, "timestamp")
    return parsed


def _parse_naver_schedule_timestamp(value: Any) -> datetime:
    parsed = _parse_timestamp(value, require_kst=False)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=ZoneInfo("Asia/Seoul"))
    return _kst(parsed, "Naver schedule timestamp")


def _kst(value: datetime, label: str) -> datetime:
    if type(value) is not datetime or value.tzinfo is None or value.utcoffset() != timedelta(hours=9):
        raise SourceValidationError(f"{label} must be timezone-aware KST (+09:00)")
    return value


def _nonnegative_int(value: Any, label: str) -> int:
    if type(value) is not int or value < 0:
        raise SourceValidationError(f"{label} must be a nonnegative integer")
    return value


def _positive_int(value: Any, label: str, *, maximum: int) -> int:
    if type(value) is not int or not 1 <= value <= maximum:
        raise SourceValidationError(f"{label} must be an integer from 1 to {maximum}")
    return value


def _optional_bool(value: Any, label: str) -> bool | None:
    if value is None or type(value) is bool:
        return value
    raise SourceValidationError(f"{label} must be boolean when present")


def _half(value: Any) -> str:
    half = _text(value, "inning half").upper()
    if half not in {"TOP", "BOTTOM"}:
        raise SourceValidationError("inning half must be TOP or BOTTOM")
    return half.lower()


def _velocity_band(velocity: float) -> str:
    lower = int(velocity // 10) * 10
    return f"{lower}-{lower + 9}"


def _source_velocity(value: Any) -> float | None:
    if value is None:
        return None
    if type(value) is str and re.fullmatch(r"\d{2,3}(?:\.\d+)?", value):
        parsed = float(value)
    elif type(value) in (int, float) and type(value) is not bool:
        parsed = float(value)
    else:
        raise SourceValidationError("pitch velocity must be numeric")
    if not math.isfinite(parsed) or not 50 <= parsed <= 180:
        raise SourceValidationError("pitch velocity is out of bounds")
    return parsed


def _retryable_response_error(error: HttpResponseError) -> bool:
    status = getattr(error, "status_code", None)
    return status == 429 or (type(status) is int and status >= 500)


def _first_nested(payload: Any, paths: Sequence[Sequence[str]]) -> Any:
    for path in paths:
        current = payload
        for component in path:
            if type(current) is not dict or component not in current:
                break
            current = current[component]
        else:
            return current
    return None


def _session_message(record: dict[str, Any]) -> tuple[str, str, str] | None:
    record_type = record.get("type")
    if record_type == "response_item":
        payload = record.get("payload")
        if type(payload) is not dict or payload.get("type") != "message":
            return None
        role = payload.get("role")
        content = payload.get("content")
        if type(role) is not str or type(content) is not list:
            return None
        parts = [item.get("text") for item in content if type(item) is dict and item.get("type") in {"input_text", "output_text"} and type(item.get("text")) is str]
        return record_type, role, "\n".join(parts)
    if record_type == "event_msg":
        payload = record.get("payload")
        if type(payload) is dict and payload.get("type") == "user_message" and type(payload.get("message")) is str:
            return record_type, "user", payload["message"]
        return None
    if record_type == "message" and type(record.get("role")) is str and type(record.get("content")) is str:
        return record_type, record["role"], record["content"]
    return None


def _candidate_term_groups(terms: Sequence[str | Sequence[str]]) -> tuple[tuple[str, ...], ...]:
    if isinstance(terms, (str, bytes)) or len(terms) > 64:
        raise SourceValidationError("candidate term groups must be a bounded sequence")
    result = []
    for raw_group in terms:
        if type(raw_group) is str:
            group = (_text(raw_group, "candidate term"),)
        else:
            if isinstance(raw_group, (str, bytes)) or not isinstance(raw_group, Sequence) or not 1 <= len(raw_group) <= 8:
                raise SourceValidationError("candidate term group must contain 1 to 8 terms")
            group = tuple(_text(term, "candidate term") for term in raw_group)
        result.append(group)
    if not result:
        raise SourceValidationError("candidate term groups must not be empty")
    return tuple(result)


def _game_message_terms(game: ScheduleRecord) -> tuple[str | tuple[str, ...], ...]:
    date_terms = (
        game.game_date.isoformat(),
        game.game_date.strftime("%m-%d"),
        f"{game.game_date.month}월 {game.game_date.day}일",
    )
    away_aliases = TEAM_MESSAGE_ALIASES[game.away_team_id]
    home_aliases = TEAM_MESSAGE_ALIASES[game.home_team_id]
    grouped = tuple(
        (date_term, away_alias, home_alias)
        for date_term in date_terms
        for away_alias in away_aliases
        for home_alias in home_aliases
    )
    return (game.game_id, game.source_game_id, *grouped)


def _message_preference(record_type: str) -> int:
    return {"response_item": 0, "message": 1, "event_msg": 2}.get(record_type, 9)


def _validate_date_range(start: date, end: date) -> None:
    if type(start) is not date or type(end) is not date:
        raise SourceValidationError("start and end must be dates")
    if start > end:
        raise SourceValidationError("start date must not be after end date")
    if (end - start).days + 1 > MAX_DATE_RANGE_DAYS:
        raise SourceValidationError(f"date range exceeds {MAX_DATE_RANGE_DAYS} days")


def _dates(start: date, end: date) -> Iterable[date]:
    current = start
    while current <= end:
        yield current
        current += timedelta(days=1)


__all__ = [
    "ApprovedExclusionsError", "CachedSnapshot", "CacheFillResult",
    "HistoricalResponseReconstruction",
    "HttpResponseError", "KST", "LocalCacheAdapter", "MergedSourceEvidence",
    "NaverHttpClient", "NaverSourceAdapter", "PitchEvent", "RawEnvelope",
    "ScheduleRecord", "SessionInventory", "SourceCacheError", "SourceError",
    "SourceEvidence", "SourcePreflight", "SourceSnapshotCache",
    "SourceValidationError", "UnsafeSourcePathError", "canonical_json_hash",
    "inventory_session", "merge_source_evidence", "normalize_lineup",
    "normalize_preview", "normalize_record", "normalize_relay",
    "normalize_relay_pitch_events", "normalize_schedule",
    "read_approved_exclusions", "reconstruct_historical_responses", "write_inventory",
]
