"""Cache-first source adapters and availability preflight for KBO model V2."""

from __future__ import annotations

from collections import defaultdict, deque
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
import time as time_module
from types import MappingProxyType
from typing import Any
from zoneinfo import ZoneInfo

import requests


KST = timezone(timedelta(hours=9))
_SESSION_MIRROR_TOLERANCE = timedelta(seconds=1)
NAVER_BASE_URL = "https://api-gw.sports.naver.com/schedule/games"
USER_AGENT = "KBO-Model-Audit/2.0 (cache-fill; contact: local-operator)"
NORMALIZED_SCHEMA_VERSION = "task6-normalized-envelope-v3"
NORMALIZER_REVISION = "kbo-model-v2-task7-relay-state-v5"

MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_PAYLOAD_BYTES = 4 * 1024 * 1024
MAX_ENVELOPE_BYTES = 8 * 1024 * 1024
MAX_SNAPSHOT_BYTES = MAX_ENVELOPE_BYTES
MAX_LOCAL_FILE_BYTES = 16 * 1024 * 1024
MAX_SESSION_LINE_BYTES = 4 * 1024 * 1024
MAX_SESSION_MESSAGES = 100_000
MAX_ROWS = 10_000
MAX_DATE_RANGE_DAYS = 366
MAX_TEXT = 2048

_SAFE_COMPONENT = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._:-]{0,126}[A-Za-z0-9])?$")
_GAME_ID = re.compile(r"^\d{8}-[A-Z0-9]+-[A-Z0-9]+(?:-G[12])?$")
_NAVER_GAME_ID = re.compile(
    r"^(?P<date>\d{8})(?P<away>[A-Z0-9]{2})(?P<home>[A-Z0-9]{2})(?P<slot>\d)(?P<year>\d{4})$"
)
_NAVER_SPECIAL_GAME_ID = re.compile(
    r"^(?P<phase>1111|2222|3333|4444|5555|6666|7777)(?P<month_day>\d{4})(?P<away>[A-Z0-9]{2})(?P<home>[A-Z0-9]{2})(?P<slot>\d)(?P<year>\d{4})$"
)
_SHA256 = re.compile(r"^sha256:[0-9a-f]{64}$")
_HIT_RESULTS = frozenset({"single", "double", "triple", "home_run"})
_OUT_RESULTS = frozenset({"out", "field_out", "strikeout", "error", "fielders_choice"})
_AT_BAT_RESULTS = _HIT_RESULTS | _OUT_RESULTS
_UNKNOWN_RELAY_RESULTS = frozenset({"unknown", "unknown_terminal", "in_play_unresolved"})
_PITCH_RESULT_CODES = MappingProxyType({
    "B": "ball", "T": "called_strike", "S": "swinging_strike",
    "F": "foul", "H": "in_play",
    "볼": "ball", "스트라이크": "called_strike", "헛스윙": "swinging_strike",
    "파울": "foul", "타격": "in_play",
})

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
    "box_score": 50,
    "play_by_play": 50,
    "schedule": 50,
    "lineup": 70,
    "visual_baseball": 60,
    "batting_cycle": 55,
    "bullpen": 50,
    "defense_catcher": 50,
    "park_weather": 45,
    "market": 40,
})

NAVER_SOURCE_PRIORITY = MappingProxyType({
    "box_score": 100,
    "play_by_play": 95,
    "schedule": 90,
    "lineup": 80,
})

_LEGACY_TEAM_MESSAGE_ALIASES = {
    "HH": ("HH", "한화"), "LG": ("LG",), "KIA": ("KIA",),
    "KT": ("KT",), "SSG": ("SSG",), "NC": ("NC",),
    "LT": ("LT", "롯데"), "OB": ("OB", "두산"),
    "SS": ("SS", "삼성"), "WO": ("WO", "키움"),
}
TEAM_MESSAGE_ALIASES = MappingProxyType({
    team_id: tuple(dict.fromkeys(
        alias
        for alias in (
            *(alias for alias, canonical_team_id in TEAM_ALIASES.items() if canonical_team_id == team_id),
            *_LEGACY_TEAM_MESSAGE_ALIASES.get(team_id, ()),
        )
    ))
    for team_id in dict.fromkeys(TEAM_ALIASES.values())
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
    walks: int | None
    home_runs: int
    hit_by_pitch: int | None = None
    walks_hbp: int | None = None
    extra_base_hits: int | None = None
    gdp: int | None = None
    lob: int | None = None
    inning_runs: tuple[int | None, ...] = ()
    unavailable_fields: tuple[str, ...] = ()


@dataclass(frozen=True)
class PitcherAppearance:
    team_id: str
    source_player_id: str
    player_name: str
    starter: bool
    outs: int
    runs: int
    batters_faced: int | None = None
    pitches: int | None = None
    hits: int | None = None
    walks: int | None = None
    hit_by_pitch: int | None = None
    walks_hbp: int | None = None
    home_runs: int | None = None
    strikeouts: int | None = None
    unavailable_fields: tuple[str, ...] = ()


@dataclass(frozen=True)
class RecordRecord:
    game_id: str
    team_batting: tuple[TeamBattingLine, ...]
    pitcher_appearances: tuple[PitcherAppearance, ...]
    regular_season: bool | None = None
    completion_status: str = "unknown"
    unavailable_fields: tuple[str, ...] = ()
    season_type: str = "unknown"


@dataclass(frozen=True)
class OfficialBatterHit:
    team_id: str
    source_player_id: str
    inning: int
    outcome: str
    source_token: str


@dataclass(frozen=True)
class OfficialBatterTotals:
    team_id: str
    source_player_id: str
    at_bats: int
    sacrifices: int
    hits: int
    walks: int


@dataclass(frozen=True)
class RelayEvent:
    game_id: str
    source_event_id: str
    inning: int
    half: str
    outs: int | None
    bases: tuple[bool | None, bool | None, bool | None]
    description: str
    batting_team_id: str | None = None
    pitcher_id: str | None = None
    batter_id: str | None = None
    event_at: datetime | None = None
    away_score: int | None = None
    home_score: int | None = None
    outcome: str | None = None
    relay_block_id: str | None = None
    option_type: int | None = None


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
    raw_result: str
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
    normalized_hash: str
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
    normalized_hash: str | None
    normalized_schema_version: str | None
    normalizer_revision: str | None
    payload: Any
    normalized: tuple[Any, ...]
    quality_flags: tuple[str, ...]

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


def read_verified_source_envelope(path: str | os.PathLike[str]) -> RawEnvelope:
    """Read one base snapshot and its approved adjacent normalized derivative."""

    path = Path(path)
    raw = _read_bounded_json(path, MAX_ENVELOPE_BYTES)
    legacy_fields = {
        "endpoint",
        "request_params",
        "fetched_at",
        "http_metadata",
        "payload_hash",
        "payload",
        "normalized",
    }
    verified_fields = legacy_fields | {"normalized_hash"}
    current_fields = verified_fields | {
        "normalized_schema_version",
        "normalizer_revision",
    }
    if type(raw) is not dict or set(raw) not in (
        legacy_fields,
        verified_fields,
        current_fields,
    ):
        raise SourceCacheError(
            f"source snapshot has invalid envelope fields: {path}"
        )
    if not _SHA256.fullmatch(
        raw["payload_hash"] if type(raw["payload_hash"]) is str else ""
    ):
        raise SourceCacheError(f"source snapshot has invalid payload hash: {path}")
    if canonical_json_hash(raw["payload"]) != raw["payload_hash"]:
        raise SourceCacheError(f"source snapshot payload hash mismatch: {path}")
    try:
        fetched_at = _parse_timestamp(raw["fetched_at"], require_kst=True)
    except SourceValidationError as error:
        raise SourceCacheError(str(error)) from error
    if type(raw["normalized"]) is not list or len(raw["normalized"]) > MAX_ROWS:
        raise SourceCacheError("source snapshot normalized rows are invalid")
    quality_flags: tuple[str, ...] = ()
    normalized_rows = raw["normalized"]
    normalized_hash: str | None = raw.get("normalized_hash")
    schema_version = raw.get("normalized_schema_version")
    normalizer_revision = raw.get("normalizer_revision")
    derivative_path = path.with_name(f"{path.stem}.{NORMALIZER_REVISION}.json")
    if derivative_path.exists():
        derivative = _read_bounded_json(derivative_path, MAX_ENVELOPE_BYTES)
        expected_derivative_fields = {
            "payload_hash",
            "normalized_schema_version",
            "normalizer_revision",
            "rows",
            "normalized_hash",
        }
        if type(derivative) is not dict or set(derivative) != expected_derivative_fields:
            raise SourceCacheError(
                f"normalized derivative fields are invalid: {derivative_path}"
            )
        if derivative["payload_hash"] != raw["payload_hash"]:
            raise SourceCacheError(
                f"normalized derivative payload hash mismatch: {derivative_path}"
            )
        normalized_rows = derivative["rows"]
        if type(normalized_rows) is not list or len(normalized_rows) > MAX_ROWS:
            raise SourceCacheError(
                f"normalized derivative rows are invalid: {derivative_path}"
            )
        normalized_hash = derivative["normalized_hash"]
        schema_version = derivative["normalized_schema_version"]
        normalizer_revision = derivative["normalizer_revision"]
    if (
        schema_version != NORMALIZED_SCHEMA_VERSION
        or normalizer_revision != NORMALIZER_REVISION
    ):
        quality_flags = ("incompatible_normalized_semantics",)
        normalized_hash = None
        schema_version = None
        normalizer_revision = None
    else:
        identity = {
            "normalized_schema_version": schema_version,
            "normalizer_revision": normalizer_revision,
            "rows": normalized_rows,
        }
        if not _SHA256.fullmatch(
            normalized_hash if type(normalized_hash) is str else ""
        ):
            raise SourceCacheError(
                f"source snapshot has invalid normalized hash: {path}"
            )
        if canonical_json_hash(identity) != normalized_hash:
            raise SourceCacheError(
                f"source snapshot normalized hash mismatch: {path}"
            )
    return RawEnvelope(
        endpoint=_text(raw["endpoint"], "endpoint"),
        request_params=_freeze_json(raw["request_params"]),
        fetched_at=fetched_at,
        http_metadata=_freeze_json(raw["http_metadata"]),
        payload_hash=raw["payload_hash"],
        normalized_hash=normalized_hash,
        normalized_schema_version=schema_version,
        normalizer_revision=normalizer_revision,
        payload=_freeze_json(raw["payload"]),
        normalized=tuple(_freeze_json(row) for row in normalized_rows),
        quality_flags=quality_flags,
    )


class SourceSnapshotCache:
    """Create-once snapshots under source/date/game/kind.json."""

    def __init__(self, root: str | os.PathLike[str], *, clock: Callable[[], datetime] | None = None) -> None:
        self.root = Path(os.path.abspath(os.fspath(root)))
        self._clock = clock or (lambda: datetime.now(KST))

    def path_for(self, source: str, game_date: date, game_id: str, kind: str) -> Path:
        if type(game_date) is not date:
            raise SourceValidationError("game_date must be a date")
        return self.root / _component(source, "source") / game_date.isoformat() / _component(game_id, "game_id") / f"{_component(kind, 'kind')}.json"

    def normalized_path_for(self, source: str, game_date: date, game_id: str, kind: str) -> Path:
        path = self.path_for(source, game_date, game_id, kind)
        return path.with_name(f"{path.stem}.{NORMALIZER_REVISION}.json")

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
        if len(payload_bytes) > MAX_PAYLOAD_BYTES:
            raise SourceValidationError("payload exceeds snapshot size limit")
        rows = tuple(normalized)
        if len(rows) > MAX_ROWS:
            raise SourceValidationError("normalized row count exceeds maximum")
        normalized_rows = [_jsonable(row) for row in rows]
        fetched_at = _kst(self._clock(), "fetched_at")
        payload_hash = "sha256:" + hashlib.sha256(payload_bytes).hexdigest()
        normalized_identity = {
            "normalized_schema_version": NORMALIZED_SCHEMA_VERSION,
            "normalizer_revision": NORMALIZER_REVISION,
            "rows": normalized_rows,
        }
        normalized_hash = canonical_json_hash(normalized_identity)
        bounded_http = _bounded_http_metadata(http_metadata)
        envelope = {
            "endpoint": endpoint,
            "request_params": _jsonable(dict(params)),
            "fetched_at": fetched_at.isoformat(),
            "http_metadata": bounded_http,
            "payload_hash": payload_hash,
            "normalized_schema_version": NORMALIZED_SCHEMA_VERSION,
            "normalizer_revision": NORMALIZER_REVISION,
            "normalized_hash": normalized_hash,
            "payload": _jsonable(payload),
            "normalized": normalized_rows,
        }
        envelope_bytes = _canonical_bytes(envelope) + b"\n"
        if len(envelope_bytes) > MAX_ENVELOPE_BYTES:
            raise SourceValidationError("complete source envelope exceeds size limit")
        path = self.path_for(source, game_date, game_id, kind)
        if path.exists():
            return self._existing_snapshot_result(
                source, game_date, game_id, kind, path, payload_hash, normalized_hash, normalized_rows,
            )
        try:
            _publish_create_once(path, envelope_bytes)
        except FileExistsError:
            return self._existing_snapshot_result(
                source, game_date, game_id, kind, path, payload_hash, normalized_hash, normalized_rows,
            )
        return CachedSnapshot(path, payload_hash, normalized_hash, True)

    def _existing_snapshot_result(
        self,
        source: str,
        game_date: date,
        game_id: str,
        kind: str,
        path: Path,
        payload_hash: str,
        normalized_hash: str,
        normalized_rows: list[Any],
    ) -> CachedSnapshot:
        existing = self.read(source, game_date, game_id, kind)
        if existing.payload_hash != payload_hash:
            raise FileExistsError(f"snapshot path contains a different payload: {path}")
        if existing.normalized_hash is None:
            return self.revise_normalized(source, game_date, game_id, kind, normalized_rows)
        if existing.normalized_hash != normalized_hash:
            raise FileExistsError(f"snapshot path contains different normalized evidence: {path}")
        return CachedSnapshot(path, payload_hash, normalized_hash, False)

    def revise_normalized(
        self,
        source: str,
        game_date: date,
        game_id: str,
        kind: str,
        normalized: Iterable[Any],
    ) -> CachedSnapshot:
        """Publish a versioned normalized derivative without modifying retained raw evidence."""
        base_path = self.path_for(source, game_date, game_id, kind)
        raw = _read_bounded_json(base_path, MAX_ENVELOPE_BYTES)
        if type(raw) is not dict or "payload" not in raw or "payload_hash" not in raw:
            raise SourceCacheError(f"source snapshot has invalid envelope fields: {base_path}")
        if canonical_json_hash(raw["payload"]) != raw["payload_hash"]:
            raise SourceCacheError(f"source snapshot payload hash mismatch: {base_path}")
        rows = [_jsonable(row) for row in tuple(normalized)]
        if len(rows) > MAX_ROWS:
            raise SourceValidationError("normalized row count exceeds maximum")
        identity = {
            "normalized_schema_version": NORMALIZED_SCHEMA_VERSION,
            "normalizer_revision": NORMALIZER_REVISION,
            "rows": rows,
        }
        normalized_hash = canonical_json_hash(identity)
        derivative = {
            "payload_hash": raw["payload_hash"],
            **identity,
            "normalized_hash": normalized_hash,
        }
        data = _canonical_bytes(derivative) + b"\n"
        if len(data) > MAX_ENVELOPE_BYTES:
            raise SourceValidationError("normalized derivative exceeds size limit")
        path = self.normalized_path_for(source, game_date, game_id, kind)
        if path.exists():
            existing = _read_bounded_json(path, MAX_ENVELOPE_BYTES)
            if existing != derivative:
                raise FileExistsError(f"normalized derivative contains different evidence: {path}")
            return CachedSnapshot(path, raw["payload_hash"], normalized_hash, False)
        try:
            _publish_create_once(path, data)
        except FileExistsError:
            existing = _read_bounded_json(path, MAX_ENVELOPE_BYTES)
            if existing != derivative:
                raise
            return CachedSnapshot(path, raw["payload_hash"], normalized_hash, False)
        return CachedSnapshot(path, raw["payload_hash"], normalized_hash, True)

    def read(self, source: str, game_date: date, game_id: str, kind: str) -> RawEnvelope:
        path = self.path_for(source, game_date, game_id, kind)
        return read_verified_source_envelope(path)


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
        monotonic_clock: Callable[[], float] | None = None,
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
        self.monotonic_clock = (
            monotonic_clock or time_module.monotonic
        )

    def get_json(
        self,
        endpoint: str,
        params: Mapping[str, Any],
        *,
        timeout_seconds: float | None = None,
    ) -> HttpJsonResult:
        if type(endpoint) is not str or not endpoint.startswith(NAVER_BASE_URL):
            raise SourceValidationError("Naver endpoint is not allowlisted")
        deadline = None
        if timeout_seconds is not None:
            if (
                isinstance(timeout_seconds, bool)
                or not isinstance(timeout_seconds, (int, float))
                or not math.isfinite(float(timeout_seconds))
                or float(timeout_seconds) <= 0
            ):
                raise SourceValidationError(
                    "Naver runtime timeout must be positive"
                )
            timeout_seconds = float(timeout_seconds)
            deadline = self.monotonic_clock() + timeout_seconds
        last_error: Exception | None = None
        for attempt in range(self.max_attempts):
            if attempt:
                self._bounded_sleep(
                    self.backoff_seconds * (2 ** (attempt - 1)),
                    deadline,
                )
            try:
                if self.rate_limit_seconds:
                    self._bounded_sleep(
                        self.rate_limit_seconds, deadline
                    )
                if deadline is None:
                    request_timeout = self.timeout
                elif attempt == 0 and not self.rate_limit_seconds:
                    request_timeout = timeout_seconds
                else:
                    request_timeout = self._remaining(deadline)
                response = self.transport.get(
                    endpoint,
                    params=dict(params),
                    headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
                    timeout=request_timeout,
                    stream=True,
                )
                try:
                    result = self._validate(response)
                    if deadline is not None:
                        self._remaining(deadline)
                    return result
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

    def _bounded_sleep(self, seconds, deadline):
        if deadline is not None and seconds >= self._remaining(deadline):
            raise TimeoutError("Naver refresh deadline exceeded")
        self.sleep(seconds)
        if deadline is not None:
            self._remaining(deadline)

    def _remaining(self, deadline):
        remaining = deadline - self.monotonic_clock()
        if remaining <= 0:
            raise TimeoutError("Naver refresh deadline exceeded")
        return remaining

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


def _source_deadline(
    timeout_seconds: float | None,
    clock: Callable[[], float],
) -> float | None:
    if timeout_seconds is None:
        return None
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, (int, float))
        or not math.isfinite(float(timeout_seconds))
        or float(timeout_seconds) <= 0
    ):
        raise SourceValidationError(
            "Naver runtime timeout must be positive"
        )
    return clock() + float(timeout_seconds)


def _source_remaining(
    deadline: float,
    clock: Callable[[], float],
) -> float:
    remaining = deadline - clock()
    if remaining <= 0:
        raise TimeoutError("Naver refresh deadline exceeded")
    return remaining


class NaverSourceAdapter:
    KINDS = ("lineup", "preview", "record", "relay")

    def __init__(
        self,
        cache: SourceSnapshotCache,
        client: NaverHttpClient,
        *,
        monotonic_clock: Callable[[], float] | None = None,
    ) -> None:
        self.cache = cache
        self.client = client
        self.monotonic_clock = (
            monotonic_clock or time_module.monotonic
        )

    def cache_date(
        self,
        game_date: date,
        *,
        timeout_seconds: float | None = None,
    ) -> tuple[CachedSnapshot, ...]:
        return self.cache_date_result(
            game_date, timeout_seconds=timeout_seconds
        ).snapshots

    def cache_date_result(
        self,
        game_date: date,
        *,
        timeout_seconds: float | None = None,
    ) -> CacheFillResult:
        if type(game_date) is not date:
            raise SourceValidationError("game date must be a date")
        deadline = _source_deadline(
            timeout_seconds, self.monotonic_clock
        )

        def fetch(endpoint, params):
            if deadline is None:
                return self.client.get_json(endpoint, params)
            remaining = _source_remaining(
                deadline, self.monotonic_clock
            )
            result = self.client.get_json(
                endpoint,
                params,
                timeout_seconds=remaining,
            )
            _source_remaining(deadline, self.monotonic_clock)
            return result

        stored: list[CachedSnapshot] = []
        snapshots_available = 0
        cache_hits = 0
        if self.cache.exists("naver", game_date, "_daily", "schedule"):
            schedule_envelope = self.cache.read("naver", game_date, "_daily", "schedule")
            if schedule_envelope.normalized_hash is None:
                revision = self.cache.revise_normalized(
                    "naver", game_date, "_daily", "schedule",
                    normalize_schedule(_jsonable(schedule_envelope.payload)),
                )
                stored.append(revision)
                schedule_envelope = self.cache.read("naver", game_date, "_daily", "schedule")
            schedule = _schedule_from_envelope(schedule_envelope)
            snapshots_available += 1
            cache_hits += 1
        else:
            params = {"categoryId": "kbo", "fromDate": game_date.isoformat(), "toDate": game_date.isoformat()}
            result = fetch(NAVER_BASE_URL, params)
            schedule = normalize_schedule(result.payload)
            snapshot = self.cache.store(source="naver", game_date=game_date, game_id="_daily", kind="schedule", endpoint=NAVER_BASE_URL, params=params, payload=result.payload, http_metadata=result.http_metadata, normalized=schedule)
            stored.append(snapshot)
            snapshots_available += 1
            cache_hits += not snapshot.written

        for game in schedule:
            if deadline is not None:
                _source_remaining(deadline, self.monotonic_clock)
            kinds = self.KINDS if game.official_status == "final" else ("lineup", "preview")
            for kind in kinds:
                if self.cache.exists("naver", game.game_date, game.game_id, kind):
                    envelope = self.cache.read("naver", game.game_date, game.game_id, kind)
                    if envelope.normalized_hash is None:
                        revision = self.cache.revise_normalized(
                            "naver", game.game_date, game.game_id, kind,
                            _normalize_cached_naver_payload(kind, _jsonable(envelope.payload), game),
                        )
                        stored.append(revision)
                    snapshots_available += 1
                    cache_hits += 1
                    continue
                endpoint = f"{NAVER_BASE_URL}/{game.source_game_id}/{kind}"
                result = fetch(endpoint, {})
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
            if game.official_status != "final":
                continue
            relay_envelope = self.cache.read("naver", game.game_date, game.game_id, "relay")
            final_inning = _relay_final_inning(relay_envelope.payload, game)
            if final_inning is None:
                # Legacy/synthetic relay contracts remain usable for preflight, but
                # Task 7 treats the missing inning pages as unavailable.
                continue
            endpoint = f"{NAVER_BASE_URL}/{game.source_game_id}/relay"
            for inning in range(1, final_inning + 1):
                if deadline is not None:
                    _source_remaining(
                        deadline, self.monotonic_clock
                    )
                page_kind = f"relay-inning-{inning:02d}"
                if self.cache.exists("naver", game.game_date, game.game_id, page_kind):
                    page_envelope = self.cache.read("naver", game.game_date, game.game_id, page_kind)
                    if page_envelope.normalized_hash is None:
                        revision = self.cache.revise_normalized(
                            "naver", game.game_date, game.game_id, page_kind,
                            _normalize_cached_naver_payload("relay", _jsonable(page_envelope.payload), game),
                        )
                        stored.append(revision)
                    _validate_cached_relay_page(
                        self.cache.read("naver", game.game_date, game.game_id, page_kind),
                        game,
                        inning,
                    )
                    snapshots_available += 1
                    cache_hits += 1
                    continue
                params = {"inning": inning}
                result = fetch(endpoint, params)
                _validate_relay_inning_page(result.payload, game, inning)
                normalized = normalize_relay(result.payload, game) + normalize_relay_pitch_events(result.payload)
                snapshot = self.cache.store(
                    source="naver",
                    game_date=game.game_date,
                    game_id=game.game_id,
                    kind=page_kind,
                    endpoint=endpoint,
                    params=params,
                    payload=result.payload,
                    http_metadata=result.http_metadata,
                    normalized=normalized,
                )
                stored.append(snapshot)
                snapshots_available += 1
                cache_hits += not snapshot.written
        if deadline is not None:
            _source_remaining(deadline, self.monotonic_clock)
        return CacheFillResult(tuple(stored), snapshots_available, cache_hits)


def _normalize_cached_naver_payload(kind: str, payload: Any, game: ScheduleRecord) -> tuple[Any, ...]:
    if kind == "lineup":
        return normalize_lineup(payload, game)
    if kind == "preview":
        return (normalize_preview(payload, game),)
    if kind == "record":
        return (normalize_record(payload, game),)
    if kind == "relay":
        return normalize_relay(payload, game) + normalize_relay_pitch_events(payload)
    raise SourceValidationError("unsupported cached Naver snapshot kind")


def _relay_final_inning(payload: Any, game: ScheduleRecord) -> int | None:
    result = payload.get("result") if isinstance(payload, Mapping) else None
    relay = result.get("textRelayData") if isinstance(result, Mapping) else None
    if relay is None:
        return None
    if not isinstance(relay, Mapping):
        raise SourceValidationError("result.textRelayData must be an object")
    if _safe_external_id(relay.get("gameId"), "source game ID") != game.source_game_id:
        raise SourceValidationError("default relay source game ID does not match schedule")
    return _positive_int(relay.get("inn"), "final relay inning", maximum=30)


def _validate_relay_inning_page(payload: Any, game: ScheduleRecord, inning: int) -> None:
    result = payload.get("result") if isinstance(payload, Mapping) else None
    relay = result.get("textRelayData") if isinstance(result, Mapping) else None
    relay = _mapping(relay, "relay inning page textRelayData")
    if _safe_external_id(relay.get("gameId"), "source game ID") != game.source_game_id:
        raise SourceValidationError("relay inning page source game ID mismatch")
    blocks = relay.get("textRelays")
    if type(blocks) is not list or not blocks:
        raise SourceValidationError("relay inning page must contain relay blocks")
    seen_blocks: set[str] = set()
    for raw in blocks:
        block = _mapping(raw, "relay inning page block")
        if _positive_int(block.get("inn"), "relay inning page block inning", maximum=30) != inning:
            raise SourceValidationError("relay inning page contains a mismatched inning")
        _current_half(block.get("homeOrAway"))
        block_hash = canonical_json_hash(block)
        if block_hash in seen_blocks:
            raise SourceValidationError("relay inning page contains duplicate blocks")
        seen_blocks.add(block_hash)


def _validate_cached_relay_page(envelope: RawEnvelope, game: ScheduleRecord, inning: int) -> None:
    if dict(envelope.request_params) != {"inning": inning}:
        raise SourceCacheError("cached relay inning page request parameters mismatch")
    _validate_relay_inning_page(_jsonable(envelope.payload), game, inning)


def normalize_schedule(payload: Any) -> tuple[ScheduleRecord, ...]:
    games = _nested_list(payload, "result", "games")
    if len(games) > 20:
        raise SourceValidationError("schedule game count exceeds maximum")
    provisional: list[ScheduleRecord] = []
    seen_source: set[str] = set()
    for raw in games:
        row = _mapping(raw, "schedule game")
        source_id = _safe_external_id(row.get("gameId"), "source game ID")
        if source_id in seen_source:
            raise SourceValidationError("duplicate source game ID")
        first_pitch = _parse_naver_schedule_timestamp(row.get("gameDateTime"))
        if _is_official_all_star_schedule(row, source_id, first_pitch):
            seen_source.add(source_id)
            continue
        away = _team(row.get("awayTeamCode"), row.get("awayTeamName"))
        home = _team(row.get("homeTeamCode"), row.get("homeTeamName"))
        if away == home:
            raise SourceValidationError("schedule teams are ambiguous")
        slot = _naver_game_slot(source_id, row, first_pitch)
        game_id = f"{first_pitch:%Y%m%d}-{away}-{home}" + (f"-G{slot}" if slot else "")
        status_value = row.get("gameStatusCode", row.get("statusCode"))
        status_raw = _text(status_value, "official status").upper()
        statuses = {"BEFORE": "scheduled", "READY": "scheduled", "SCHEDULED": "scheduled", "STARTED": "in_progress", "LIVE": "in_progress", "PLAY": "in_progress", "END": "final", "ENDED": "final", "RESULT": "final", "CANCEL": "cancelled", "CANCELED": "cancelled", "CANCELLED": "cancelled", "POSTPONED": "postponed"}
        if status_raw not in statuses:
            raise SourceValidationError(f"unknown official status: {status_raw}")
        official_status = "cancelled" if row.get("cancel") is True else statuses[status_raw]
        venue_value = row.get("stadium")
        venue = _text(venue_value, "venue") if venue_value is not None else None
        provisional.append(ScheduleRecord(game_id, source_id, first_pitch.date(), away, home, venue, first_pitch, official_status))
        seen_source.add(source_id)
    grouped: dict[str, list[ScheduleRecord]] = defaultdict(list)
    for game in provisional:
        grouped[game.game_id].append(game)
    result: list[ScheduleRecord] = []
    for game_id, records in grouped.items():
        if len(records) == 1:
            result.append(records[0])
            continue
        special_doubleheader = (
            len(records) == 2
            and not game_id.endswith(("-G1", "-G2"))
            and all(_NAVER_SPECIAL_GAME_ID.fullmatch(game.source_game_id) is not None for game in records)
            and records[0].first_pitch != records[1].first_pitch
        )
        if not special_doubleheader:
            raise SourceValidationError("duplicate stable game ID")
        for slot, game in enumerate(sorted(records, key=lambda item: (item.first_pitch, item.source_game_id)), 1):
            result.append(ScheduleRecord(
                f"{game_id}-G{slot}", game.source_game_id, game.game_date, game.away_team_id,
                game.home_team_id, game.venue, game.first_pitch, game.official_status,
            ))
    return tuple(sorted(result, key=lambda item: (item.first_pitch, item.game_id)))


def _is_official_all_star_schedule(row: Mapping[str, Any], source_id: str, first_pitch: datetime) -> bool:
    match = re.fullmatch(r"9999(?P<month_day>\d{4})(?P<away>WE|EA)(?P<home>WE|EA)0(?P<year>\d{4})", source_id)
    if match is None:
        return False
    names = {"WE": "나눔", "EA": "드림"}
    return (
        match["month_day"] == first_pitch.strftime("%m%d")
        and match["year"] == first_pitch.strftime("%Y")
        and match["away"] != match["home"]
        and row.get("awayTeamCode") == match["away"]
        and row.get("homeTeamCode") == match["home"]
        and row.get("awayTeamName") == names[match["away"]]
        and row.get("homeTeamName") == names[match["home"]]
    )


def normalize_lineup(payload: Any, game: ScheduleRecord) -> tuple[LineupPlayer, ...]:
    result_data = payload.get("result") if type(payload) is dict else None
    if type(result_data) is dict and "lineUpData" in result_data:
        if result_data["lineUpData"] is None:
            return ()
        lineup_data = _mapping(result_data["lineUpData"], "result.lineUpData")
        sides = (
            ("awayTeamLineUp", game.away_team_id),
            ("homeTeamLineUp", game.home_team_id),
        )
        result: list[LineupPlayer] = []
        seen_players: set[str] = set()
        for side_name, team in sides:
            side = _mapping(lineup_data.get(side_name), f"result.lineUpData.{side_name}")
            rows = side.get("fullLineUp")
            if type(rows) is not list or len(rows) != 10:
                raise SourceValidationError(f"{side_name}.fullLineUp must contain one starter and nine batters")
            batting_orders: set[int] = set()
            starter_count = 0
            for raw in rows:
                row = _mapping(raw, "lineup player")
                source_id = _safe_external_id(row.get("playerCode"), "lineup player ID")
                if source_id in seen_players:
                    raise SourceValidationError("duplicate lineup player ID")
                position = _text(row.get("positionName"), "lineup position")
                is_pitcher = position == "선발투수"
                order = row.get("batorder")
                if is_pitcher:
                    if order is not None:
                        raise SourceValidationError("starting pitcher cannot have a batting order")
                    starter_count += 1
                else:
                    if type(order) is not int or not 1 <= order <= 9:
                        raise SourceValidationError("batting order must be an integer from 1 to 9")
                    if order in batting_orders:
                        raise SourceValidationError("duplicate batting order")
                    batting_orders.add(order)
                result.append(LineupPlayer(
                    game.game_id,
                    source_id,
                    _text(row.get("playerName"), "player name"),
                    team,
                    order,
                    _lineup_hand(row.get("hitType"), pitcher=is_pitcher),
                    position,
                    True,
                ))
                seen_players.add(source_id)
            if starter_count != 1 or batting_orders != set(range(1, 10)):
                raise SourceValidationError(f"{side_name} must contain one starter and batting slots 1 through 9")
        return tuple(result)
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
    if type(result_data) is dict and "previewData" in result_data and preview_data is None:
        return PreviewRecord(game.game_id, ())
    if type(preview_data) is dict:
        rows = []
        cancelled = False
        starters_undeclared = False
        preview_game_info = preview_data.get("gameInfo")
        if preview_game_info is not None:
            preview_game_info = _mapping(preview_game_info, "previewData.gameInfo")
            cancel_flag = preview_game_info.get("cancelFlag")
            if cancel_flag not in (None, "Y", "N"):
                raise SourceValidationError("preview cancelFlag must be Y or N")
            cancelled = cancel_flag == "Y"
            starters_undeclared = (
                "aPCode" in preview_game_info
                and "hPCode" in preview_game_info
                and preview_game_info.get("aPCode") == ""
                and preview_game_info.get("hPCode") == ""
            )
            preview_away = preview_game_info.get("aCode")
            preview_home = preview_game_info.get("hCode")
            if preview_away is not None and preview_home is not None and (_team(preview_away), _team(preview_home)) != (game.away_team_id, game.home_team_id):
                raise SourceValidationError("preview game teams do not match schedule")
        for side, scheduled_team in (("awayStarter", game.away_team_id), ("homeStarter", game.home_team_id)):
            starter = preview_data.get(side)
            if starter is None:
                continue
            starter = _mapping(starter, f"previewData.{side}")
            player = _mapping(starter.get("playerInfo"), f"previewData.{side}.playerInfo")
            season = _mapping(starter.get("currentSeasonStats"), f"previewData.{side}.currentSeasonStats")
            if not player and (cancelled or starters_undeclared):
                continue
            declared_team = season.get("teamCode")
            if declared_team is not None and _team(declared_team) != scheduled_team:
                raise SourceValidationError("preview starter team disagrees with scheduled side")
            rows.append({
                "teamCode": scheduled_team,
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
    _require_complete_pitcher_contract(pitchers, game)
    return RecordRecord(game.game_id, tuple(batting), tuple(pitchers))


def normalize_record_batter_hits(payload: Any, game: ScheduleRecord) -> tuple[OfficialBatterHit, ...]:
    """Expose final official batter hit rulings for legacy normalized envelopes."""
    batter_rows = _normalized_record_batter_rows(payload, game)
    hits: list[OfficialBatterHit] = []
    for team, row in batter_rows:
        player_id = _safe_external_id(row.get("playerCode"), "batter player ID")
        expected_hits = _nonnegative_int(row.get("hit"), "official batter hit total")
        player_hits: list[OfficialBatterHit] = []
        for inning in range(1, 31):
            value = row.get(f"inn{inning}")
            if value in (None, ""):
                continue
            token = _text(value, f"official batter inning {inning} result")
            outcome = _compact_official_hit_outcome(token)
            if outcome is not None:
                player_hits.append(OfficialBatterHit(team, player_id, inning, outcome, token))
        if len(player_hits) != expected_hits:
            raise SourceValidationError("official batter hit total disagrees with narrow inning result tokens")
        hits.extend(player_hits)
    return tuple(hits)


def normalize_record_batter_totals(payload: Any, game: ScheduleRecord) -> tuple[OfficialBatterTotals, ...]:
    return tuple(
        OfficialBatterTotals(
            team,
            _safe_external_id(row.get("playerCode"), "batter player ID"),
            _nonnegative_int(row.get("ab"), "official batter at-bat total"),
            sum(
                1
                for inning in range(1, 31)
                if type(row.get(f"inn{inning}")) is str
                and re.fullmatch(r"[가-힣1-9]{1,4}희(?:비|번)", row[f"inn{inning}"])
            ),
            _nonnegative_int(row.get("hit"), "official batter hit total"),
            _nonnegative_int(row.get("bb"), "official batter walk total"),
        )
        for team, row in _normalized_record_batter_rows(payload, game)
    )


def _normalized_record_batter_rows(payload: Any, game: ScheduleRecord) -> tuple[tuple[str, Mapping[str, Any]], ...]:
    if not isinstance(payload, Mapping):
        raise SourceValidationError("record payload must be an object")
    result_data = payload.get("result")
    if not isinstance(result_data, Mapping):
        raise SourceValidationError("record result must be an object")
    record_data = result_data.get("recordData")
    if not isinstance(record_data, Mapping):
        raise SourceValidationError("recordData must be an object")
    boxscore = record_data.get("battersBoxscore")
    if not isinstance(boxscore, Mapping):
        raise SourceValidationError("recordData.battersBoxscore must be an object")
    result: list[tuple[str, Mapping[str, Any]]] = []
    seen_players: set[str] = set()
    for side, team in (("away", game.away_team_id), ("home", game.home_team_id)):
        rows = boxscore.get(side)
        if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes)) or len(rows) > 100:
            raise SourceValidationError(f"battersBoxscore.{side} must be a bounded list")
        for raw in rows:
            if not isinstance(raw, Mapping):
                raise SourceValidationError(f"battersBoxscore.{side} row must be an object")
            row = raw
            player_id = _safe_external_id(row.get("playerCode"), "batter player ID")
            if player_id in seen_players:
                raise SourceValidationError("duplicate official batter player ID")
            result.append((team, row))
            seen_players.add(player_id)
    return tuple(result)


def _compact_official_hit_outcome(token: str) -> str | None:
    if re.fullmatch(r"(?:[가-힣]{1,4}|[1-9])안", token):
        return "single"
    if re.fullmatch(r"[가-힣]{1,4}2", token):
        return "double"
    if re.fullmatch(r"[가-힣]{1,4}3", token):
        return "triple"
    if re.fullmatch(r"[가-힣]{1,4}홈", token):
        return "home_run"
    return None


def normalize_relay(payload: Any, game: ScheduleRecord) -> tuple[RelayEvent, ...]:
    current_rows = _current_relay_options(payload)
    if current_rows is not None:
        result = []
        identity_counts: dict[str, int] = defaultdict(int)
        terminal_outcomes = _consolidated_relay_outcomes(current_rows)
        block_ids: dict[int, str] = {}
        for _, relay, option in current_rows:
            identity = id(relay)
            if identity in block_ids:
                continue
            inning = _positive_int(relay.get("inn"), "inning", maximum=30)
            half = _current_half(relay.get("homeOrAway"))
            sequences = [
                _integer_text(item.get("seqno"), "relay sequence", minimum=0, maximum=1_000_000)
                for _, candidate_relay, item in current_rows
                if candidate_relay is relay
            ]
            block_ids[identity] = _safe_external_id(
                f"{inning}-{half}-block-{min(sequences)}", "relay block ID",
            )
        for source_game_id, relay, option in current_rows:
            inning = _positive_int(relay.get("inn"), "inning", maximum=30)
            half = _current_half(relay.get("homeOrAway"))
            _validate_relay_title(relay, half)
            sequence = _integer_text(option.get("seqno"), "relay sequence", minimum=0, maximum=1_000_000)
            base_event_id = f"{inning}-{half}-{sequence}"
            identity_counts[base_event_id] += 1
            event_id = _safe_external_id(
                base_event_id if identity_counts[base_event_id] == 1 else f"{base_event_id}-{identity_counts[base_event_id]}",
                "relay event ID",
            )
            state = _mapping(option.get("currentGameState"), "relay currentGameState")
            outs = _integer_text(state.get("out"), "relay outs", minimum=0, maximum=3)
            event_at = _optional_pitch_timestamp(option.get("ptsPitchId")) if _is_pitch_option(option) else None
            pitcher = _optional_relay_identity(state.get("pitcher"), "relay pitcher ID")
            batter = _optional_relay_identity(state.get("batter"), "relay batter ID")
            option_type = option.get("type")
            if option_type is None:
                option_type = 1 if _is_pitch_option(option) else None
            else:
                option_type = _integer_text(option_type, "relay option type", minimum=0, maximum=99)
            result.append(RelayEvent(
                game.game_id,
                event_id,
                inning,
                half,
                outs,
                tuple(_occupied(state.get(name), f"relay {name}") for name in ("base1", "base2", "base3")),
                _text(option.get("text", ""), "relay description", allow_empty=True),
                game.away_team_id if half == "top" else game.home_team_id,
                pitcher,
                batter,
                event_at,
                _optional_integer_text(state.get("awayScore"), "relay away score", minimum=0, maximum=100),
                _optional_integer_text(state.get("homeScore"), "relay home score", minimum=0, maximum=100),
                terminal_outcomes.get(id(option)),
                block_ids[id(relay)],
                option_type,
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
        result.append(RelayEvent(
            game.game_id,
            event_id,
            inning,
            half,
            outs,
            bases,
            _text(row.get("description", ""), "relay description", allow_empty=True),
            game.away_team_id if half == "top" else game.home_team_id,
        ))
        seen.add(event_id)
    return tuple(result)


def normalize_relay_pitch_events(payload: Any) -> tuple[PitchEvent, ...]:
    current_rows = _current_relay_options(payload)
    if current_rows is not None:
        result = []
        identity_counts: dict[str, int] = defaultdict(int)
        for index, (source_game_id, relay, option) in enumerate(current_rows):
            if not _is_pitch_option(option):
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
            pitch_call = _PITCH_RESULT_CODES.get(raw_result.upper(), _PITCH_RESULT_CODES.get(raw_result, "unknown"))
            terminal_result = _following_plate_result(current_rows, index, state.get("batter"))
            if terminal_result is not None:
                normalized_result = terminal_result if pitch_call != "unknown" else "unknown_terminal"
            elif pitch_call == "in_play":
                normalized_result = "in_play_unresolved"
            else:
                normalized_result = pitch_call
            timestamp_value = option.get("ptsPitchId")
            pitch_timestamp = _optional_pitch_timestamp(timestamp_value)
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
                raw_result,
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
        raw_result = _text(row.get("result"), "pitch result")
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
            raw_result.lower(),
            raw_result,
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
    batter_events = tuple(event for event in event_rows if event.batter_id == batter_id)
    unknown_prior = tuple(event for event in batter_events if event.result in _UNKNOWN_RELAY_RESULTS and (event.event_at is None or event.event_at < target))
    terminal = tuple(event for event in batter_events if event.result in _AT_BAT_RESULTS)
    if any(event.event_at is None for event in terminal):
        hashes = tuple(sorted(canonical_json_hash(event.canonical_data()) for event in terminal))
        known_times = sorted(event.event_at for event in terminal if event.event_at is not None)
        coverage = ReconstructionCoverage(len(terminal), known_times[0] if known_times else None, known_times[-1] if known_times else None, target)
        return HistoricalResponseReconstruction(False, batter_id, (), (), coverage, hashes, "relay_pitch_timestamp_missing")
    relevant = sorted((event for event in terminal if event.event_at is not None and event.event_at < target), key=lambda item: (item.event_at, item.source_game_id, item.source_event_id))
    coverage = ReconstructionCoverage(len(relevant), relevant[0].event_at if relevant else None, relevant[-1].event_at if relevant else None, target)
    hashes = tuple(sorted(canonical_json_hash(event.canonical_data()) for event in relevant))
    if unknown_prior:
        unknown_hashes = tuple(canonical_json_hash(event.canonical_data()) for event in unknown_prior)
        return HistoricalResponseReconstruction(False, batter_id, (), (), coverage, tuple(sorted((*hashes, *unknown_hashes))), "relay_result_unknown")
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

    def inspect_file(
        self,
        path: str | os.PathLike[str],
        *,
        target_first_pitch: datetime,
        source_kind: str,
        priority: int,
        naive_timezone: ZoneInfo | None = None,
        game: ScheduleRecord | None = None,
    ) -> SourceEvidence:
        source_path = Path(path)
        data_bytes = _read_bounded_bytes(source_path, MAX_LOCAL_FILE_BYTES)
        raw_hash = "sha256:" + hashlib.sha256(data_bytes).hexdigest()
        try:
            payload = json.loads(data_bytes.decode("utf-8"), object_pairs_hook=_unique_object)
        except (UnicodeDecodeError, json.JSONDecodeError, SourceValidationError) as error:
            raise SourceValidationError(f"local cache file is not valid JSON: {source_path}: {error}") from error
        scoped_payload = payload
        scope_flag = None
        if game is not None:
            scoped_payload, scope_flag = _candidate_local_payload(payload, source_kind, game)
        normalized_hash = canonical_json_hash(scoped_payload)
        timestamp_value = _first_nested(payload, self.TIMESTAMP_PATHS)
        flags: list[str] = []
        embedded = None
        available = True
        if scope_flag is not None:
            available = False
            flags.append(scope_flag)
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


def _candidate_local_payload(payload: Any, source_kind: str, game: ScheduleRecord) -> tuple[Any, str | None]:
    if type(payload) is not dict:
        return {"game_id": game.game_id}, "candidate_scope_unproven"

    if source_kind == "market":
        games = payload.get("games")
        if type(games) is dict:
            same_pair_unscoped = False
            for raw in games.values():
                if type(raw) is not dict:
                    continue
                scope = _mapping_scope_status(raw, game)
                if scope == "conflict":
                    return {"game_id": game.game_id}, "candidate_scope_conflict"
                if scope == "match":
                    return {"away_team_id": game.away_team_id, "home_team_id": game.home_team_id, "game": raw}, None
                if _mapping_team_pair(raw) == (game.away_team_id, game.home_team_id):
                    same_pair_unscoped = True
            if same_pair_unscoped and _doubleheader_number(game.game_id) is not None:
                return {"game_id": game.game_id}, "candidate_scope_unproven"
            return {"game_id": game.game_id}, "candidate_not_present"

    matched_game, matched_scope_flag = _matched_game_mapping(payload, game)
    if matched_scope_flag is not None:
        return {"game_id": game.game_id}, matched_scope_flag
    if source_kind == "lineup":
        teams = payload.get("teams")
        if type(teams) is dict:
            selected = _selected_team_mapping(teams, game)
            if selected is None:
                return {"game_id": game.game_id}, "candidate_not_present"
            urls = [row.get("source_url") for row in selected.values() if type(row) is dict]
            if len(urls) == 2 and all(type(url) is str and game.source_game_id in url for url in urls):
                return {"game_id": game.game_id, "teams": selected}, None
            if matched_game is None:
                return {"game_id": game.game_id, "teams": selected}, "candidate_scope_unproven"
            return {"game": matched_game, "teams": selected}, None
        lineups = payload.get("lineups")
        if type(lineups) is dict and matched_game is not None:
            selected = _selected_team_mapping(lineups, game)
            if selected is not None:
                return {"game": matched_game, "lineups": selected}, None

    if source_kind == "batting_cycle":
        teams = payload.get("teams") if type(payload.get("teams")) is dict else payload
        selected = _selected_team_mapping(teams, game)
        if selected is not None:
            return {"away_team_id": game.away_team_id, "home_team_id": game.home_team_id, "teams": selected}, None
        return {"game_id": game.game_id}, "candidate_not_present"

    if source_kind == "visual_baseball":
        metadata = payload.get("metadata")
        if type(metadata) is dict:
            scope = _mapping_scope_status(metadata, game, allow_game_key=True)
            if scope == "conflict":
                return {"game_id": game.game_id}, "candidate_scope_conflict"
            if scope == "match":
                return {"game_id": game.game_id, "metadata": metadata, "payload": payload.get("payload")}, None
        return {"game_id": game.game_id}, "candidate_scope_unproven"

    if source_kind == "box_score":
        for key in (game.source_game_id, game.game_id):
            if key in payload:
                return {"game_id": game.game_id, "record": payload[key]}, None
        if matched_game is not None:
            return {"game": matched_game}, None
        return {"game_id": game.game_id}, "candidate_not_present"

    if matched_game is not None:
        return {"game": matched_game}, None
    return {"game_id": game.game_id}, "candidate_scope_unproven"


def _matched_game_mapping(
    payload: Mapping[str, Any], game: ScheduleRecord
) -> tuple[Mapping[str, Any] | None, str | None]:
    matched: Mapping[str, Any] | None = None
    conflict = False
    game_meta = payload.get("game_meta")
    if type(game_meta) is dict:
        for key, raw in game_meta.items():
            if type(raw) is not dict:
                continue
            scoped = dict(raw)
            if _GAME_ID.fullmatch(key):
                scoped.setdefault("game_id", key)
            elif key == game.source_game_id:
                scoped.setdefault("source_game_id", key)
            status = _mapping_scope_status(scoped, game)
            conflict = conflict or status == "conflict"
            if status == "match":
                matched = raw
    games = payload.get("games")
    candidates = games.values() if type(games) is dict else games if type(games) is list else ()
    for raw in candidates:
        if type(raw) is not dict:
            continue
        status = _mapping_scope_status(raw, game)
        conflict = conflict or status == "conflict"
        if status == "match":
            matched = raw
    status = _mapping_scope_status(payload, game)
    conflict = conflict or status == "conflict"
    if status == "match":
        matched = payload
    if conflict:
        return None, "candidate_scope_conflict"
    return matched, None


def _mapping_matches_game(value: Mapping[str, Any], game: ScheduleRecord, *, allow_game_key: bool = False) -> bool:
    return _mapping_scope_status(value, game, allow_game_key=allow_game_key) == "match"


def _mapping_scope_status(
    value: Mapping[str, Any],
    game: ScheduleRecord,
    *,
    allow_game_key: bool = False,
) -> str:
    game_matches: list[bool] = []
    team_matches: list[bool] = []
    for key in ("game_id",):
        if value.get(key) is not None:
            game_matches.append(value.get(key) == game.game_id)
    for key in ("gameId", "source_game_id", "sourceGameId"):
        if value.get(key) is not None:
            game_matches.append(value.get(key) in {game.source_game_id, game.game_id})
    try:
        declared_number = _declared_doubleheader_number(value)
    except SourceValidationError:
        return "conflict"
    if declared_number is not None:
        game_matches.append(declared_number == _doubleheader_number(game.game_id))

    pair_supplied = any(
        key in value
        for key in ("away", "awayTeam", "awayTeamCode", "home", "homeTeam", "homeTeamCode")
    )
    if pair_supplied:
        team_matches.append(
            _mapping_team_pair(value) == (game.away_team_id, game.home_team_id)
        )
    if allow_game_key and type(value.get("game_key")) is str:
        game_key = re.sub(r"(?:^|\s)(?:G[12]|[12]차전)(?=\s|$)", " ", value["game_key"], flags=re.IGNORECASE).strip()
        parts = [part.strip() for part in re.split(r"\s*(?:@|:|\bvs\.?\b)\s*", game_key, flags=re.IGNORECASE) if part.strip()]
        if len(parts) == 2:
            first, second = _optional_team(parts[0]), _optional_team(parts[1])
            team_matches.append((first, second) in {
                (game.away_team_id, game.home_team_id),
                (game.home_team_id, game.away_team_id),
            })

    if game_matches and any(game_matches) and not all(game_matches):
        return "conflict"
    if team_matches and any(team_matches) and not all(team_matches):
        return "conflict"
    game_agrees = all(game_matches) if game_matches else None
    team_agrees = all(team_matches) if team_matches else None
    if game_agrees is True and team_agrees is False:
        return "conflict"
    if game_matches:
        return "match" if game_agrees and team_agrees is not False else "unmatched"
    if team_agrees:
        return "match" if _doubleheader_number(game.game_id) is None else "unproven"
    return "unmatched" if team_matches else "unproven"


def _mapping_team_pair(value: Mapping[str, Any]) -> tuple[str | None, str | None]:
    away = _optional_team(value.get("away", value.get("awayTeam", value.get("awayTeamCode"))))
    home = _optional_team(value.get("home", value.get("homeTeam", value.get("homeTeamCode"))))
    return away, home


def _doubleheader_number(game_id: str) -> int | None:
    match = re.search(r"-G([12])$", game_id)
    return int(match.group(1)) if match else None


def _declared_doubleheader_number(value: Mapping[str, Any]) -> int | None:
    declared: list[int] = []
    for key in ("doubleheader", "doubleheader_game", "game_number", "gameNumber"):
        marker = value.get(key)
        if marker in (1, "1", "G1", "1차전"):
            declared.append(1)
        elif marker in (2, "2", "G2", "2차전"):
            declared.append(2)
        elif marker is not None:
            raise SourceValidationError("doubleheader marker is invalid")
    game_key = value.get("game_key")
    if type(game_key) is str:
        markers = re.findall(r"(?:^|\s)(G[12]|[12]차전)(?:\s|$)", game_key.upper())
        declared.extend(1 if marker in {"G1", "1차전"} else 2 for marker in markers)
    if len(set(declared)) > 1:
        raise SourceValidationError("doubleheader markers conflict")
    return declared[0] if declared else None


def _optional_team(value: Any) -> str | None:
    if value is None:
        return None
    try:
        return _team(value)
    except SourceValidationError:
        return None


def _selected_team_mapping(teams: Mapping[str, Any], game: ScheduleRecord) -> dict[str, Any] | None:
    selected: dict[str, Any] = {}
    for key, value in teams.items():
        team = _optional_team(key)
        if team in {game.away_team_id, game.home_team_id}:
            if team in selected:
                return None
            selected[team] = value
    if set(selected) != {game.away_team_id, game.home_team_id}:
        return None
    return {team: selected[team] for team in (game.away_team_id, game.home_team_id)}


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
    candidate_records: list[tuple[str, str, str, SessionMessageLocation]] = []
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
                parsed_timestamp = _parse_timestamp(timestamp_raw, require_kst=False)
                if parsed_timestamp.tzinfo is None or parsed_timestamp.utcoffset() is None:
                    raise SourceValidationError("session timestamps must include an explicit UTC offset")
                timestamp = parsed_timestamp.astimezone(KST)
            except (OverflowError, ValueError, SourceValidationError):
                continue
            message = _session_message(record)
            if message is None:
                continue
            record_type, role, text = message
            if role not in {"user", "assistant"}:
                continue
            first = timestamp if first is None or timestamp < first else first
            last = timestamp if last is None or timestamp > last else last
            for game_id, term_groups in normalized_terms.items():
                if not any(all(term in text for term in group) for group in term_groups):
                    continue
                text_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
                location = SessionMessageLocation(timestamp, role, record_type, line_number, start_offset)
                candidate_records.append((game_id, role, text_hash, location))
                if len(candidate_records) > MAX_SESSION_MESSAGES:
                    raise SourceValidationError("session indexed message count exceeds maximum")
    if first is None or last is None:
        raise SourceValidationError("session contains no accepted user/assistant message timestamps")
    candidate_records.sort(key=lambda item: (
        item[3].timestamp,
        _message_preference(item[3].record_type),
        item[3].line_number,
        item[3].byte_offset,
        item[0],
    ))
    clusters: dict[str, dict[int, SessionMessageLocation]] = {
        game_id: {} for game_id in normalized_terms
    }
    mirror_index: dict[str, dict[tuple[str, str, str, int], deque[tuple[int, SessionMessageLocation]]]] = {
        game_id: {} for game_id in normalized_terms
    }
    next_cluster_id = 0
    for game_id, role, text_hash, location in candidate_records:
        bucket = int(location.timestamp.timestamp())
        mirror_entry = _take_session_mirror(
            mirror_index[game_id], role, text_hash, location.record_type, bucket, location
        )
        if mirror_entry is not None:
            cluster_id, _ = mirror_entry
            clusters[game_id][cluster_id] = _canonical_session_location(
                clusters[game_id][cluster_id], location
            )
            continue
        cluster_id = next_cluster_id
        next_cluster_id += 1
        clusters[game_id][cluster_id] = location
        mirror_index[game_id].setdefault(
            (role, text_hash, location.record_type, bucket), deque()
        ).append((cluster_id, location))
    window_start = datetime.combine(start, time.min, tzinfo=KST)
    window_end = datetime.combine(end + timedelta(days=1), time.min, tzinfo=KST)
    frozen_locations = MappingProxyType({
        game_id: tuple(sorted(
            messages.values(),
            key=lambda item: (item.timestamp, item.line_number),
        ))
        for game_id, messages in sorted(clusters.items())
    })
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
        audit_games = tuple(game for game in games if game.official_status == "final")
        if not audit_games:
            global_flags.append("no_candidate_games")
        terms = {game.game_id: _game_message_terms(game) for game in audit_games}
        session = inventory_session(session_path, start=start, end=end, candidate_terms=terms)
        if not session.audit_window_covered:
            global_flags.append("session_window_incomplete")
        exclusions = read_approved_exclusions(approved_exclusions_path, set(terms))
        extracted_by_game: dict[str, list[Any]] = defaultdict(list)
        selected_by_game: dict[str, Any] = {}
        extraction_failure: str | None = None
        try:
            # Keep this import local: legacy_extract uses the source schedule types.
            from analysis_tools.model_v2.legacy_extract import (
                LegacyExtractionError,
                extract_pregame_candidates,
            )

            extracted_records = extract_pregame_candidates(session_path, tuple(games))
        except LegacyExtractionError as error:
            extraction_failure = error.reason_code
            global_flags.append(f"pregame_extraction_failed:{error.reason_code}")
            extracted_records = ()
        except OSError:
            extraction_failure = "session_io"
            global_flags.append("pregame_extraction_failed:session_io")
            extracted_records = ()
        for record in extracted_records:
            extracted_by_game[record.game_id].append(record)
            if record.selected and record.eligible and record.generated_at < record.scheduled_first_pitch:
                selected_by_game[record.game_id] = record
        rows = []
        for game in games:
            audit_candidate = game.official_status == "final"
            source_status = {kind: False for kind in self.SOURCE_KINDS}
            local_evidence = {
                kind: self._local_evidence(game, kind)
                for kind in (*self.OPTIONAL_KINDS, "box_score")
            }
            snapshot_evidence = {
                kind: self._snapshot_evidence(game, kind)
                for kind in ("schedule", "lineup", "box_score", "play_by_play")
            }
            merged_by_kind: dict[str, MergedSourceEvidence] = {}
            evidence_contract: dict[str, Any] = {}
            for kind in self.SOURCE_KINDS:
                evidence_rows = tuple((*snapshot_evidence.get(kind, ()), *local_evidence.get(kind, ())))
                if evidence_rows:
                    merged = merge_source_evidence(evidence_rows)
                    merged_by_kind[kind] = merged
                    evidence_contract[kind] = {
                        "selected": _jsonable(merged.selected),
                        "evidence": [_jsonable(item) for item in merged.evidence],
                        "flags": list(merged.flags),
                    }
                else:
                    evidence_contract[kind] = {"selected": None, "evidence": [], "flags": []}

            source_status["schedule"] = any(item.available for item in snapshot_evidence["schedule"])
            selected_pregame = selected_by_game.get(game.game_id)
            selected_locations = ()
            if selected_pregame is not None:
                selected_locations = tuple(
                    location
                    for location in session.candidate_messages.get(game.game_id, ())
                    if (
                        location.line_number == selected_pregame.source_line_number
                        and location.record_type == selected_pregame.record_type
                        and location.timestamp == selected_pregame.generated_at
                    )
                )
            messages = selected_locations
            source_status["session"] = selected_pregame is not None
            source_status["lineup"] = bool(merged_by_kind.get("lineup") and merged_by_kind["lineup"].selected.available)
            for kind in ("visual_baseball", "batting_cycle", "bullpen", "defense_catcher", "park_weather", "market"):
                source_status[kind] = bool(merged_by_kind.get(kind) and merged_by_kind[kind].selected.available)
            source_status["box_score"] = audit_candidate and any(item.available for item in snapshot_evidence["box_score"])
            source_status["play_by_play"] = audit_candidate and any(item.available for item in snapshot_evidence["play_by_play"])
            missing_required = []
            if audit_candidate:
                if not source_status["schedule"]:
                    missing_required.append("schedule")
                if not (source_status["box_score"] or source_status["play_by_play"]):
                    missing_required.append("official_postgame")
                if not source_status["session"]:
                    missing_required.append("timestamped_pregame_claim")
            missing_optional = sorted(kind for kind in self.OPTIONAL_KINDS if not source_status[kind])
            flags = [f"optional_source_missing:{kind}" for kind in missing_optional]
            flags.extend(
                f"{kind}:{flag}" for kind, merged in merged_by_kind.items() for flag in merged.flags
            )
            if not audit_candidate:
                flags.append(f"non_audit_candidate:{game.official_status}")
            if session.candidate_messages.get(game.game_id) and selected_pregame is None:
                flags.append("candidate_message_not_pregame")
            if extraction_failure is not None:
                flags.append(f"pregame_extraction_failed:{extraction_failure}")
            elif audit_candidate and selected_pregame is None:
                flags.append("pregame_extraction_no_selected_record")
            excluded = audit_candidate and game.game_id in exclusions
            rows.append({
                "game_id": game.game_id,
                "source_game_id": game.source_game_id,
                "first_pitch": game.first_pitch.isoformat(),
                "official_status": game.official_status,
                "audit_candidate": audit_candidate,
                "candidate_classification": "final" if audit_candidate else f"non_final:{game.official_status}",
                "sources": source_status,
                "source_evidence": evidence_contract,
                "pregame_evidence": {
                    "selected": _jsonable(selected_pregame) if selected_pregame is not None else None,
                    "candidates": [
                        _jsonable(record)
                        for record in extracted_by_game.get(game.game_id, ())
                    ],
                },
                "missing_required": missing_required,
                "missing_optional": missing_optional,
                "data_quality_flags": sorted(flags),
                "pregame_message_locations": [_jsonable(location) for location in messages],
                "approved_exclusion": excluded,
                "ready": not audit_candidate or not missing_required or excluded,
            })
        candidate_rows = [row for row in rows if row["audit_candidate"]]
        ready = bool(candidate_rows) and not global_flags and all(row["ready"] for row in candidate_rows)
        # Reviewed game exclusions do not waive a globally incomplete/partial session.
        if global_flags:
            ready = False
        return {
            "schema_version": 1,
            "audit_window": {"start": start.isoformat(), "end": end.isoformat()},
            "ready": ready,
            "candidate_game_count": len(candidate_rows),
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

    def _snapshot_evidence(self, game: ScheduleRecord, kind: str) -> tuple[SourceEvidence, ...]:
        snapshot_kind = {"schedule": "schedule", "lineup": "lineup", "box_score": "record", "play_by_play": "relay"}[kind]
        game_id = "_daily" if kind == "schedule" else game.game_id
        if not self.source_cache.exists("naver", game.game_date, game_id, snapshot_kind):
            return ()
        envelope = self.source_cache.read("naver", game.game_date, game_id, snapshot_kind)
        flags = list(envelope.quality_flags)
        available = envelope.normalized_hash is not None
        normalized: Any = envelope.normalized
        if kind == "schedule":
            normalized = _jsonable(game)
        elif kind == "lineup":
            if not _lineup_snapshot_exact(envelope, game):
                available = False
                flags.append("normalized_evidence_incomplete")
            if envelope.fetched_at >= game.first_pitch:
                available = False
                flags.append("timestamp_not_pregame")
        elif kind == "box_score" and not _record_snapshot_complete(envelope, game):
            available = False
            flags.append("normalized_evidence_incomplete")
        elif kind == "play_by_play" and not _relay_snapshot_complete(envelope, game):
            available = False
            flags.append("normalized_evidence_incomplete")
        return (SourceEvidence(
            kind,
            envelope.payload_hash,
            canonical_json_hash(normalized),
            self.source_cache.path_for("naver", game.game_date, game_id, snapshot_kind),
            envelope.fetched_at,
            NAVER_SOURCE_PRIORITY[kind],
            available,
            tuple(sorted(set(flags))),
        ),)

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
                evidence_rows.append(self.local.inspect_file(path, target_first_pitch=game.first_pitch, source_kind=kind, priority=SOURCE_PRIORITY.get(kind, 0), naive_timezone=naive_zone, game=game))
            except (OSError, SourceError):
                continue
        return tuple(sorted(evidence_rows, key=lambda item: (-item.priority, str(item.source_path))))


def _lineup_snapshot_exact(envelope: RawEnvelope, game: ScheduleRecord) -> bool:
    if not envelope.normalized:
        return False
    teams: set[str] = set()
    orders: dict[str, set[int]] = defaultdict(set)
    starters: dict[str, int] = defaultdict(int)
    for row in envelope.normalized:
        if not isinstance(row, Mapping) or row.get("game_id") != game.game_id:
            return False
        team = row.get("team_id")
        if team not in {game.away_team_id, game.home_team_id}:
            return False
        teams.add(team)
        order = row.get("batting_order")
        if order is None:
            if row.get("position") != "선발투수" or row.get("starter") is not True:
                return False
            starters[team] += 1
        elif type(order) is int and 1 <= order <= 9:
            orders[team].add(order)
        else:
            return False
    return teams == {game.away_team_id, game.home_team_id} and all(
        starters[team] == 1 and orders[team] == set(range(1, 10)) for team in teams
    )


def _record_snapshot_complete(envelope: RawEnvelope, game: ScheduleRecord) -> bool:
    if len(envelope.normalized) != 1 or not isinstance(envelope.normalized[0], Mapping):
        return False
    record = envelope.normalized[0]
    if record.get("game_id") != game.game_id:
        return False
    batting = record.get("team_batting")
    pitchers = record.get("pitcher_appearances")
    if not isinstance(batting, Sequence) or isinstance(batting, (str, bytes)) or len(batting) != 2:
        return False
    if not isinstance(pitchers, Sequence) or isinstance(pitchers, (str, bytes)) or not pitchers:
        return False
    scheduled = {game.away_team_id, game.home_team_id}
    batting_teams = {row.get("team_id") for row in batting if isinstance(row, Mapping)}
    if batting_teams != scheduled or len(batting_teams) != len(batting):
        return False
    pitcher_teams: set[str] = set()
    starter_counts: dict[str, int] = defaultdict(int)
    player_ids: set[str] = set()
    for row in pitchers:
        if not isinstance(row, Mapping):
            return False
        team = row.get("team_id")
        player_id = row.get("source_player_id")
        starter = row.get("starter")
        outs = row.get("outs")
        if team not in scheduled or type(player_id) is not str or not player_id or player_id in player_ids:
            return False
        if type(starter) is not bool or type(outs) is not int or outs < 0:
            return False
        pitcher_teams.add(team)
        player_ids.add(player_id)
        starter_counts[team] += int(starter)
    return pitcher_teams == scheduled and all(starter_counts[team] == 1 for team in scheduled)


def _relay_snapshot_complete(envelope: RawEnvelope, game: ScheduleRecord) -> bool:
    """Accept Naver's exact type-99 separator block for an officially final game.

    The block ``no`` is a relay ordinal (observed as 95, 97, and 99), not the
    terminal type. ``titleStyle`` and the matching option ``type`` carry 99.
    """
    if game.official_status != "final":
        return False
    relay_rows = [row for row in envelope.normalized if isinstance(row, Mapping) and "game_id" in row]
    if not relay_rows or any(row.get("game_id") != game.game_id for row in relay_rows):
        return False
    payload = envelope.payload
    if not isinstance(payload, Mapping):
        return False
    result = payload.get("result")
    relay = result.get("textRelayData") if isinstance(result, Mapping) else None
    if not isinstance(relay, Mapping) or relay.get("gameId") != game.source_game_id:
        return False
    blocks = relay.get("textRelays")
    if not isinstance(blocks, Sequence) or isinstance(blocks, (str, bytes)):
        return False
    separator = "====================================="
    for block in blocks:
        if not isinstance(block, Mapping):
            continue
        if (
            type(block.get("no")) is not int
            or block["no"] < 0
            or block.get("statusCode") != 0
            or block.get("title") != separator
            or block.get("titleStyle") != "99"
        ):
            continue
        options = block.get("textOptions")
        if not isinstance(options, Sequence) or isinstance(options, (str, bytes)):
            continue
        for option in options:
            if not isinstance(option, Mapping) or option.get("type") != 99 or option.get("text") != separator:
                continue
            state = option.get("currentGameState")
            if not isinstance(state, Mapping):
                continue
            try:
                _integer_text(state.get("out"), "terminal relay outs", minimum=0, maximum=3)
                _integer_text(state.get("awayScore"), "terminal away score", minimum=0, maximum=100)
                _integer_text(state.get("homeScore"), "terminal home score", minimum=0, maximum=100)
            except SourceValidationError:
                continue
            return True
    return False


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
    boxes = _mapping(record_data.get("pitchersBoxscore"), "recordData.pitchersBoxscore")
    appearances: list[PitcherAppearance] = []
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
            walks = _optional_nonnegative_int(row.get("bb"), "pitcher walks")
            walks_hbp = _optional_nonnegative_int(row.get("bbhp"), "pitcher BB+HBP")
            hit_by_pitch = None
            if walks is not None and walks_hbp is not None:
                if walks_hbp < walks:
                    raise SourceValidationError("pitcher BB+HBP must be greater than or equal to walks")
                hit_by_pitch = walks_hbp - walks
            optional_values = {
                "batters_faced": _optional_nonnegative_int(row.get("pa"), "pitcher batters faced"),
                "pitches": _optional_nonnegative_int(row.get("bf"), "pitcher pitch count"),
                "hits": _optional_nonnegative_int(row.get("hit"), "pitcher hits"),
                "walks": walks,
                "hit_by_pitch": hit_by_pitch,
                "walks_hbp": walks_hbp,
                "home_runs": _optional_nonnegative_int(row.get("hr"), "pitcher home runs"),
                "strikeouts": _optional_nonnegative_int(row.get("kk"), "pitcher strikeouts"),
            }
            appearances.append(PitcherAppearance(
                team,
                source_id,
                _text(row.get("name"), "pitcher name"),
                index == 0,
                _baseball_innings_to_outs(row.get("inn")),
                _nonnegative_int(row.get("r"), "pitcher runs"),
                **optional_values,
                unavailable_fields=tuple(sorted(name for name, value in optional_values.items() if value is None)),
            ))
            seen.add(source_id)
    _require_complete_pitcher_contract(appearances, game)

    scoreboard = record_data.get("scoreBoard")
    rheb = None
    innings = None
    if scoreboard is not None:
        scoreboard = _mapping(scoreboard, "recordData.scoreBoard")
        rheb = _mapping(scoreboard.get("rheb"), "recordData.scoreBoard.rheb")
        innings = scoreboard.get("inn")
        if innings is not None:
            innings = _mapping(innings, "recordData.scoreBoard.inn")
    pitching_totals = record_data.get("teamPitchingBoxscore")
    if pitching_totals is not None:
        pitching_totals = _mapping(pitching_totals, "recordData.teamPitchingBoxscore")
    if rheb is None and pitching_totals is None:
        raise SourceValidationError("recordData requires scoreBoard.rheb or teamPitchingBoxscore")
    key_stats = record_data.get("todayKeyStats")
    if key_stats is not None:
        key_stats = _mapping(key_stats, "recordData.todayKeyStats")

    batting_rows: list[TeamBattingLine] = []
    for batting_side, team, opponent_side in (("away", away, "home"), ("home", home, "away")):
        if rheb is not None:
            official = _mapping(rheb.get(batting_side), f"scoreBoard.rheb.{batting_side}")
            runs = _nonnegative_int(_first_present(official, "r", "runs"), f"{batting_side} runs")
            hits = _nonnegative_int(_first_present(official, "h", "hit", "hits"), f"{batting_side} hits")
            walks_hbp = _nonnegative_int(_first_present(official, "b", "bbhp"), f"{batting_side} BB+HBP")
        else:
            assert pitching_totals is not None
            official = _mapping(pitching_totals.get(opponent_side), f"{opponent_side} pitching total")
            runs = _nonnegative_int(official.get("r"), f"{batting_side} runs")
            hits = _nonnegative_int(official.get("hit"), f"{batting_side} hits")
            walks_hbp = _nonnegative_int(official.get("bbhp"), f"{batting_side} BB+HBP")

        opposing = tuple(row for row in appearances if row.team_id != team)
        exact_split = bool(opposing) and all(row.walks is not None and row.hit_by_pitch is not None for row in opposing)
        walks = sum(row.walks or 0 for row in opposing) if exact_split else None
        hit_by_pitch = sum(row.hit_by_pitch or 0 for row in opposing) if exact_split else None
        if exact_split and walks + hit_by_pitch != walks_hbp:
            raise SourceValidationError(f"{batting_side} official BB+HBP disagrees with opposing pitcher splits")

        stats = _mapping(key_stats.get(batting_side), f"todayKeyStats.{batting_side}") if key_stats is not None else {}
        home_runs = _optional_nonnegative_int(stats.get("hr"), f"{batting_side} home runs")
        if home_runs is None and pitching_totals is not None:
            total = _mapping(pitching_totals.get(opponent_side), f"{opponent_side} pitching total")
            home_runs = _optional_nonnegative_int(total.get("hr"), f"{batting_side} home runs")
        if home_runs is None:
            raise SourceValidationError(f"{batting_side} home runs are unavailable")
        gdp = _optional_nonnegative_int(stats.get("gd"), f"{batting_side} GDP")
        inning_runs = _inning_run_values(innings.get(batting_side), batting_side) if innings is not None else ()
        unavailable = {
            "walks": walks is None,
            "hit_by_pitch": hit_by_pitch is None,
            "extra_base_hits": True,
            "gdp": gdp is None,
            "lob": True,
            "inning_runs": not inning_runs,
        }
        batting_rows.append(TeamBattingLine(
            team,
            runs,
            hits,
            walks,
            home_runs,
            hit_by_pitch,
            walks_hbp,
            None,
            gdp,
            None,
            inning_runs,
            tuple(sorted(name for name, missing in unavailable.items() if missing)),
        ))

    game_flag = game_info.get("gameFlag")
    flag_text = str(game_flag) if type(game_flag) in (str, int) and type(game_flag) is not bool else ""
    if re.fullmatch(r"\d", flag_text):
        regular_season = flag_text == "0"
        season_type = {"0": "regular", "1": "preseason", "4": "wild_card", "5": "postseason"}.get(flag_text, f"nonregular-{flag_text}")
    else:
        regular_season = None
        season_type = "unknown"
    status_code = game_info.get("statusCode")
    completion_status = "final" if status_code in ("4", 4) else "unknown"
    record_unavailable = []
    if regular_season is None:
        record_unavailable.append("regular_season")
    if completion_status == "unknown":
        record_unavailable.append("completion_status")
    return RecordRecord(
        game_id=game.game_id,
        team_batting=tuple(batting_rows),
        pitcher_appearances=tuple(appearances),
        regular_season=regular_season,
        completion_status=completion_status,
        unavailable_fields=tuple(record_unavailable),
        season_type=season_type,
    )


def _require_complete_pitcher_contract(appearances: Sequence[PitcherAppearance], game: ScheduleRecord) -> None:
    scheduled = {game.away_team_id, game.home_team_id}
    teams = {row.team_id for row in appearances}
    starter_counts = {
        team: sum(row.starter for row in appearances if row.team_id == team)
        for team in scheduled
    }
    if teams != scheduled:
        raise SourceValidationError("record must contain pitcher appearances for both scheduled teams")
    if any(count != 1 for count in starter_counts.values()):
        raise SourceValidationError("record must contain exactly one starting pitcher for each scheduled team")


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
    closed_halves: set[tuple[int, str]] = set()
    pitch_ids_by_half: dict[tuple[int, str], set[str]] = defaultdict(set)
    for raw_relay in relay_rows:
        relay = _mapping(raw_relay, "text relay")
        inning = _positive_int(relay.get("inn"), "inning", maximum=30)
        half = _current_half(relay.get("homeOrAway"))
        half_key = (inning, half)
        if half_key in closed_halves:
            continue
        options = relay.get("textOptions")
        if type(options) is not list:
            raise SourceValidationError("text relay options must be a list")
        normalized_options = [_mapping(raw_option, "text relay option") for raw_option in options]
        block_pitch_ids = {
            str(option.get("ptsPitchId"))
            for option in normalized_options
            if _is_pitch_option(option) and _optional_pitch_timestamp(option.get("ptsPitchId")) is not None
        }
        if block_pitch_ids & pitch_ids_by_half[half_key]:
            continue
        pitch_ids_by_half[half_key].update(block_pitch_ids)
        has_inning_header = False
        for option in normalized_options:
            flattened.append((source_game_id, relay, option))
            has_inning_header = has_inning_header or option.get("type") == 0
            if len(flattened) > MAX_ROWS:
                raise SourceValidationError("flattened text relay count exceeds maximum")
        if has_inning_header:
            closed_halves.add(half_key)
    indexed = tuple(enumerate(flattened))
    return [row for _, row in sorted(indexed, key=lambda item: _relay_option_sort_key(item[1], item[0]))]


def _relay_option_sort_key(
    row: tuple[str, dict[str, Any], dict[str, Any]],
    original_index: int,
) -> tuple[int, int, datetime, int]:
    _, relay, option = row
    inning = _positive_int(relay.get("inn"), "inning", maximum=30)
    sequence = _integer_text(option.get("seqno"), "relay sequence", minimum=0, maximum=1_000_000)
    timestamp = _optional_pitch_timestamp(option.get("ptsPitchId")) if _is_pitch_option(option) else None
    return (inning, sequence, timestamp or datetime.max.replace(tzinfo=KST), original_index)


def _is_pitch_option(option: Mapping[str, Any]) -> bool:
    option_type = option.get("type")
    if option_type is not None:
        return option_type == 1
    return any(key in option for key in ("pitchResult", "speed", "ptsPitchId"))


def _consolidated_relay_outcomes(
    rows: Sequence[tuple[str, dict[str, Any], dict[str, Any]]],
) -> dict[int, str]:
    """Attach one batter result to each PA block's final official state."""
    blocks: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for _, relay, option in rows:
        blocks[id(relay)].append(option)
    outcomes: dict[int, str] = {}
    for options in blocks.values():
        groups: dict[tuple[int | None, Any], list[tuple[int, dict[str, Any]]]] = defaultdict(list)
        anchor_index: int | None = None
        anchor_batter: Any = None
        for index, option in enumerate(options):
            if option.get("type") in (0, 1, 8):
                state = option.get("currentGameState")
                anchor_index = index
                anchor_batter = state.get("batter") if type(state) is dict else None
            if option.get("type") not in (13, 23):
                continue
            state = option.get("currentGameState")
            terminal_batter = state.get("batter") if type(state) is dict else None
            if anchor_batter not in (None, "") and terminal_batter != anchor_batter:
                continue
            groups[(anchor_index, terminal_batter)].append((index, option))

        for candidates in groups.values():
            normalized = []
            for index, option in candidates:
                outcome = _terminal_relay_outcome(option.get("text"))
                state = _mapping(option.get("currentGameState"), "relay terminal currentGameState")
                sequence = _integer_text(option.get("seqno"), "relay sequence", minimum=0, maximum=1_000_000)
                text_value = option.get("text")
                description = " ".join(text_value.split()) if type(text_value) is str else ""
                normalized.append((index, option, outcome, sequence, description, state))
            signatures = {
                (outcome, description, canonical_json_hash(state))
                for _, _, outcome, _, description, state in normalized
            }
            sequences = [sequence for _, _, _, sequence, _, _ in normalized]
            if len(signatures) != 1 or max(sequences) - min(sequences) > 2:
                raise SourceValidationError("relay plate appearance has duplicate batter terminal outcomes")
            chosen_index, _, outcome, _, _, _ = max(normalized, key=lambda item: item[3])
            if outcome is None:
                continue
            boundary = next(
                (index for index in range(chosen_index + 1, len(options)) if options[index].get("type") in (1, 8)),
                len(options),
            )
            outcomes[id(options[boundary - 1])] = outcome
    return outcomes


def _following_plate_result(
    rows: Sequence[tuple[str, dict[str, Any], dict[str, Any]]],
    pitch_index: int,
    batter_id: Any,
) -> str | None:
    """Map Naver's post-pitch relay text to the preceding terminal pitch.

    B/T/S/F/H are pitch calls, not batting-average opportunities. Only a
    subsequent plate-appearance result before the next pitch can make the
    current pitch an at-bat result.
    """
    pitch_relay = rows[pitch_index][1]
    for _, relay, option in rows[pitch_index + 1:]:
        if relay is not pitch_relay:
            return None
        if _is_pitch_option(option):
            return None
        state = option.get("currentGameState")
        if type(state) is dict and state.get("batter") not in (None, batter_id):
            return None
        if option.get("type") == 8:
            return None
        if option.get("type") not in (13, 23):
            continue
        text_value = option.get("text")
        if type(text_value) is not str:
            continue
        text = " ".join(text_value.split())
        if not text:
            continue
        if "볼넷" in text or "고의4구" in text:
            return "walk"
        if "몸에 맞" in text:
            return "hit_by_pitch"
        if "희생" in text:
            return "sacrifice"
        if "타격방해" in text:
            return "interference"
        if "홈런" in text:
            return "home_run"
        if "3루타" in text:
            return "triple"
        if "2루타" in text:
            return "double"
        if "안타" in text or "1루타" in text:
            return "single"
        if "실책" in text:
            return "error"
        if "야수선택" in text:
            return "fielders_choice"
        if "삼진" in text:
            return "strikeout"
        if any(label in text for label in ("아웃", "병살타", "땅볼", "뜬공", "라인드라이브")):
            return "out"
    return None


def _terminal_relay_outcome(value: Any) -> str | None:
    """Normalize only enumerated official terminal outcome tokens."""
    if type(value) is not str:
        return None
    text = " ".join(value.split())
    if not text:
        return None
    if "몸에 맞" in text:
        return "hit_by_pitch"
    if "고의4구" in text or "볼넷" in text:
        return "walk"
    if "홈런" in text:
        return "home_run"
    if "3루타" in text:
        return "triple"
    if "2루타" in text:
        return "double"
    if "병살타" in text:
        return "double_play"
    if "안타" in text or "1루타" in text:
        return "single"
    if "삼진" in text:
        return "strikeout"
    if "실책" in text:
        return "error"
    if "야수선택" in text:
        return "fielders_choice"
    if any(token in text for token in ("아웃", "땅볼", "뜬공", "라인드라이브")):
        return "out"
    return None


def baseball_innings_to_outs(value: Any) -> int:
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


_baseball_innings_to_outs = baseball_innings_to_outs


def _hand_from_text(value: Any) -> str | None:
    if value is None:
        return None
    text = _text(value, "handedness descriptor")
    if text.startswith("좌"):
        return "L"
    if text.startswith("우"):
        return "R"
    raise SourceValidationError("handedness descriptor is ambiguous")


def _lineup_hand(value: Any, *, pitcher: bool) -> str | None:
    if value is None:
        return None
    descriptor = _text(value, "lineup handedness")
    if pitcher:
        if descriptor.startswith("좌"):
            return "L"
        if descriptor.startswith("우"):
            return "R"
    else:
        if descriptor.endswith("좌타"):
            return "L"
        if descriptor.endswith("우타"):
            return "R"
        if descriptor.endswith("양타"):
            return "S"
    raise SourceValidationError("lineup handedness is ambiguous")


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


def _optional_integer_text(value: Any, label: str, *, minimum: int, maximum: int) -> int | None:
    if value is None:
        return None
    return _integer_text(value, label, minimum=minimum, maximum=maximum)


def _optional_nonnegative_int(value: Any, label: str) -> int | None:
    if value is None:
        return None
    return _nonnegative_int(value, label)


def _optional_external_id(value: Any, label: str) -> str | None:
    if value is None:
        return None
    return _safe_external_id(value, label)


def _optional_relay_identity(value: Any, label: str) -> str | None:
    if value is None or value == "":
        return None
    return _safe_external_id(value, label)


def _optional_pitch_timestamp(value: Any) -> datetime | None:
    if value is None or value == "-1":
        return None
    return _pitch_id_timestamp(value)


def _first_present(values: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in values:
            return values[key]
    return None


def _inning_run_values(value: Any, side: str) -> tuple[int | None, ...]:
    if type(value) is not list or not value or len(value) > 30:
        raise SourceValidationError(f"scoreBoard.inn.{side} must be a bounded nonempty list")
    result: list[int | None] = []
    for raw in value:
        if raw in (None, "-"):
            result.append(None)
        else:
            result.append(_nonnegative_int(raw, f"{side} inning runs"))
    return tuple(result)


def _occupied(value: Any, label: str) -> bool:
    if type(value) is int:
        return value != 0
    if type(value) is str and value.isdigit():
        return int(value) != 0
    raise SourceValidationError(f"{label} has invalid runner state")


def _current_half(value: Any) -> str:
    if value in ("0", 0):
        return "top"
    if value in ("1", 1):
        return "bottom"
    raise SourceValidationError("current relay homeOrAway must be 0 or 1")


def _validate_relay_title(relay: Mapping[str, Any], half: str) -> None:
    title = relay.get("title")
    if type(title) is not str:
        return
    if "회초" in title and half != "top":
        raise SourceValidationError("relay inning title conflicts with top/away mapping")
    if "회말" in title and half != "bottom":
        raise SourceValidationError("relay inning title conflicts with bottom/home mapping")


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
            raise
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


def _naver_game_slot(source_id: str, row: Mapping[str, Any], first_pitch: datetime) -> int:
    away_code = _text(row.get("awayTeamCode"), "raw away team code").upper()
    home_code = _text(row.get("homeTeamCode"), "raw home team code").upper()
    special = _NAVER_SPECIAL_GAME_ID.fullmatch(source_id)
    if special is not None:
        try:
            source_date = datetime.strptime(special["year"] + special["month_day"], "%Y%m%d").date()
        except ValueError as error:
            raise SourceValidationError("Naver source game ID has an invalid special-phase date") from error
        date_shift = (first_pitch.date() - source_date).days
        allowed_postponement = special["phase"] == "7777" and 1 <= date_shift <= 7
        if (
            (source_date != first_pitch.date() and not allowed_postponement)
            or special["away"] != away_code
            or special["home"] != home_code
            or special["year"] != first_pitch.strftime("%Y")
        ):
            raise SourceValidationError("Naver source game ID disagrees with schedule date, teams, or year")
        slot = int(special["slot"])
        if slot not in {0, 1, 2}:
            raise SourceValidationError("Naver source game ID slot must be 0, 1, or 2")
        return slot
    match = _NAVER_GAME_ID.fullmatch(source_id)
    if match is None:
        if re.match(r"^\d{8}", source_id):
            raise SourceValidationError("Naver source game ID has an invalid contract")
        return 0
    expected_date = first_pitch.strftime("%Y%m%d")
    expected_year = first_pitch.strftime("%Y")
    if (match["date"], match["away"], match["home"], match["year"]) != (
        expected_date,
        away_code,
        home_code,
        expected_year,
    ):
        raise SourceValidationError("Naver source game ID disagrees with schedule date, teams, or year")
    slot = int(match["slot"])
    if slot not in {0, 1, 2}:
        raise SourceValidationError("Naver source game ID slot must be 0, 1, or 2")
    return slot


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
    if value is None or value in ("0", 0, 0.0):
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
    game_number = _doubleheader_number(game.game_id)
    markers = (f"G{game_number}", f"{game_number}차전") if game_number is not None else (None,)
    grouped = tuple(
        tuple(term for term in (date_term, away_alias, home_alias, marker) if term is not None)
        for date_term in date_terms
        for away_alias in away_aliases
        for home_alias in home_aliases
        for marker in markers
    )
    return (game.game_id, game.source_game_id, *grouped)


def _message_preference(record_type: str) -> int:
    return {"response_item": 0, "message": 1, "event_msg": 2}.get(record_type, 9)


def _is_session_mirror(left: SessionMessageLocation, right: SessionMessageLocation) -> bool:
    """Treat cross-format copies within one second as one emitted message."""
    return (
        left.role == right.role
        and left.record_type != right.record_type
        and abs(left.timestamp - right.timestamp) <= _SESSION_MIRROR_TOLERANCE
    )


def _take_session_mirror(
    index: dict[tuple[str, str, str, int], deque[tuple[int, SessionMessageLocation]]],
    role: str,
    text_hash: str,
    record_type: str,
    bucket: int,
    location: SessionMessageLocation,
) -> tuple[int, SessionMessageLocation] | None:
    candidates: list[
        tuple[
            tuple[str, str, str, int],
            bool,
            tuple[int, SessionMessageLocation],
        ]
    ] = []
    for opposite_type in ("response_item", "message", "event_msg"):
        if opposite_type == record_type:
            continue
        for candidate_bucket in (bucket - 1, bucket, bucket + 1):
            key = (role, text_hash, opposite_type, candidate_bucket)
            entries = index.get(key)
            if not entries:
                continue
            endpoints = ((True, entries[0]),)
            if candidate_bucket != bucket and len(entries) > 1:
                endpoints += ((False, entries[-1]),)
            for from_left, entry in endpoints:
                if _is_session_mirror(entry[1], location):
                    candidates.append((key, from_left, entry))
    if not candidates:
        return None
    key, from_left, entry = min(
        candidates,
        key=lambda candidate: _mirror_match_key(candidate[2][1], location),
    )
    entries = index[key]
    removed = entries.popleft() if from_left else entries.pop()
    if not entries:
        del index[key]
    assert removed == entry
    return entry


def _mirror_match_key(left: SessionMessageLocation, right: SessionMessageLocation) -> tuple[Any, ...]:
    return (
        abs(left.timestamp - right.timestamp),
        min(left.timestamp, right.timestamp),
        _message_preference(left.record_type),
        left.line_number,
    )


def _canonical_session_location(left: SessionMessageLocation, right: SessionMessageLocation) -> SessionMessageLocation:
    return min(
        (left, right),
        key=lambda item: (item.timestamp, _message_preference(item.record_type), item.line_number, item.byte_offset),
    )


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
    "PitcherAppearance", "RecordRecord", "RelayEvent", "ScheduleRecord",
    "SessionInventory", "SourceCacheError", "SourceError", "TeamBattingLine",
    "SourceEvidence", "SourcePreflight", "SourceSnapshotCache",
    "SourceValidationError", "UnsafeSourcePathError", "canonical_json_hash",
    "baseball_innings_to_outs", "inventory_session", "merge_source_evidence", "normalize_lineup",
    "normalize_preview", "normalize_record", "normalize_relay",
    "normalize_relay_pitch_events", "normalize_schedule",
    "read_approved_exclusions", "read_verified_source_envelope",
    "reconstruct_historical_responses", "write_inventory",
]
