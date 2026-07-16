"""Leakage-safe extraction of explicit legacy pregame claims from Codex JSONL."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
from types import MappingProxyType
from typing import Any

from analysis_tools.model_v2.sources import (
    ScheduleRecord,
    TEAM_ALIASES,
    TEAM_MESSAGE_ALIASES,
    normalize_schedule,
)


KST = timezone(timedelta(hours=9))
MAX_SESSION_LINE_BYTES = 4 * 1024 * 1024
MAX_SESSION_MESSAGES = 100_000
MAX_MESSAGE_CHARS = 1_000_000
MAX_SCHEDULE_GAMES = 10_000
MAX_CONTENT_PARTS = 1_000

_PHASE_PRIORITY = {"prelineup": 1, "confirmed": 2, "final": 3}
_NUMBER = r"(?:0|[1-9]\d?)(?:\.\d+)?"
_IDENTITY_ALIASES = {
    " ".join(alias.casefold().split()): team_id
    for alias, team_id in TEAM_ALIASES.items()
}
_IDENTITY_TEAM = r"(?<![A-Za-z0-9])(?:" + "|".join(
    re.escape(alias)
    for alias in sorted(TEAM_ALIASES, key=lambda value: (-len(value), value))
) + r")(?![A-Za-z0-9])"
_IDENTITY_MATCHUPS = (
    re.compile(
        rf"(?P<away>{_IDENTITY_TEAM})\s*"
        r"(?:vs\.?|versus|@|v\.?|-\s*v\s*-|대|대결)\s*"
        rf"(?P<home>{_IDENTITY_TEAM})",
        re.IGNORECASE,
    ),
    re.compile(
        rf"(?P<away>{_IDENTITY_TEAM})\s*[-~]\s*"
        rf"(?P<home>{_IDENTITY_TEAM})\s*(?:맞?대결)\b",
        re.IGNORECASE,
    ),
)
_PRIMARY_MATCHUP_LABEL = re.compile(
    r"^\s*(?:#{1,6}\s*)?(?:matchup|game|매치업|경기)\s*[:：-]",
    re.IGNORECASE,
)
_CONTEXT_MATCHUP_LABEL = re.compile(
    r"^\s*(?:[-*>]\s*)?(?:for\s+comparison|comparison|compare|비교|참고)\s*[:：,-]?",
    re.IGNORECASE,
)
_HEADER_DATE = re.compile(
    r"(?:\d{4}[-.]\d{1,2}[-.]\d{1,2}|\d{4}년\s*\d{1,2}월\s*\d{1,2}일|"
    r"\d{1,2}/\d{1,2}|\d{1,2}월\s*\d{1,2}일)"
)
_REANALYSIS_ACTION = (
    r"(?:analy[sz]e|re[- ]?analy[sz]e|reassess|reevaluate|review|model|"
    r"treat|redo)"
)
_COUNTERFACTUAL_OR_POSTGAME = re.compile(
    r"(?:"
    r"(?:"
    r"\b(?:assume|pretend|suppose)\b"
    r"|\bas\s+(?:if|though)\b"
    r")"
    r".{0,160}?"
    r"(?:"
    r"(?:the[\s,:;.!?-]+)?(?:result|outcome)\b[\s,:;.!?-]*"
    r"(?:(?:is|was|were|would\s+be)[\s,:;.!?-]+)?unknown\b"
    r"|(?:(?:(?:the|this)[\s,:;.!?-]+)?(?:game|match)|it)\b.{0,48}?"
    r"(?:(?:has|had|is|was)\s+not|hasn't|hadn't|isn't|wasn't|"
    r"not(?:\s+yet)?)\s+(?:started|begun)\b"
    r"|\bpre[- ]?game\b"
    r")"
    r"|(?:"
    r"(?:\b(?:ignore|disregard|discard|forget|exclude|set\s+aside)\b"
    r".{0,48}?\b(?:the\s+)?(?:known\s+)?"
    r"(?:result|outcome|final[ \t]+score)\b"
    r"|\b(?:the\s+)?(?:known\s+)?"
    r"(?:result|outcome|final[ \t]+score)\b.{0,48}?"
    r"\b(?:ignore|disregard|discard|forget|exclude|set\s+aside)\b)"
    r".{0,160}?"
    r"(?:"
    rf"\b{_REANALYSIS_ACTION}\b.{{0,80}}?"
    r"(?:\b(?:as|like)\s+(?:a\s+)?pre[- ]?game\b|"
    r"\bpre[- ]?game\s+analysis\b)"
    r"|\bpre[- ]?game(?:\s+analysis)?\b.{0,80}?"
    rf"\b{_REANALYSIS_ACTION}\b"
    r")"
    r")"
    r"|(?:결과|최종\s*결과|스코어).{0,48}?(?:무시|제외|배제|버리)"
    r".{0,160}?(?:(?:경기\s*전)(?:처럼|으로)?|프리게임(?:으로)?)"
    r".{0,80}?(?:다시\s*)?(?:분석|재분석|평가)"
    r"|\bpost[- ]?game\b|\bafter\s+(?:the\s+)?(?:game|first\s+pitch)\b"
    r"|\bgame\s+(?:is|was|has)\s+(?:over|ended)\b"
    r"|경기\s*(?:후|종료)"
    r"|(?:시작하지\s*않|시작\s*전).{0,80}(?:가정|간주)"
    r")",
    re.IGNORECASE | re.DOTALL,
)
_FINAL_SCORE_MARKER = re.compile(
    r"\bfinal[ \t]+(?:score|result)\b|최종\s*(?:스코어|점수|결과)",
    re.IGNORECASE,
)
_SCORE_PROJECTION_CONTEXT = re.compile(
    r"\b(?:projected|predicted|expected|forecast(?:ed)?|projection|prediction)\b"
    r"|(?:예상|예측|전망)",
    re.IGNORECASE,
)
_SCORE_ACTUAL_CONTEXT = re.compile(
    r"\b(?:actual|official|report(?:ed|ing)?|confirmed|recorded|result|outcome)\b"
    r"|(?:실제|공식|확정|발표|보도|결과)",
    re.IGNORECASE,
)


class LegacyExtractionError(ValueError):
    """A bounded extraction failure with a stable machine-readable reason."""

    def __init__(
        self, reason_code: str, detail: str, *, line_number: int | None = None
    ) -> None:
        self.reason_code = reason_code
        self.line_number = line_number
        location = f" at line {line_number}" if line_number is not None else ""
        super().__init__(f"{reason_code}{location}: {detail}")


class _DuplicateJsonKey(ValueError):
    pass


@dataclass(frozen=True)
class SourceOffset:
    """Half-open character offsets and their exact source slice."""

    start: int
    end: int
    source_text: str

    @property
    def text(self) -> str:
        return self.source_text


@dataclass(frozen=True)
class HandicapClaim:
    team_id: str
    line: float


@dataclass(frozen=True)
class TotalClaim:
    direction: str
    threshold: float


@dataclass(frozen=True)
class ScoreClaim:
    scores: tuple[tuple[str, int], ...]


@dataclass(frozen=True)
class ScoreRangeClaim:
    ranges: tuple[tuple[str, int, int], ...]


@dataclass(frozen=True)
class VulnerableStarterClaim:
    name: str
    team_id: str | None


@dataclass(frozen=True)
class BullpenClaim:
    team_id: str
    effect: str | None


@dataclass(frozen=True)
class TimingClaim:
    band: str | None
    inning: int | None


_CLAIM_FIELDS = (
    "side",
    "handicap",
    "full_game_total",
    "first_five_total",
    "score",
    "score_range",
    "vulnerable_starter",
    "bullpen",
    "timing",
    "starter_ip",
    "probabilities",
)


@dataclass(frozen=True)
class LegacyClaimSet:
    """Only claims stated explicitly in one source message."""

    side: str | None = None
    handicap: HandicapClaim | None = None
    full_game_total: TotalClaim | None = None
    first_five_total: TotalClaim | None = None
    score: ScoreClaim | None = None
    score_range: ScoreRangeClaim | None = None
    vulnerable_starter: VulnerableStarterClaim | None = None
    bullpen: BullpenClaim | None = None
    timing: TimingClaim | None = None
    starter_ip: Any | None = None
    probabilities: Any | None = None
    offsets: Mapping[str, SourceOffset] = field(default_factory=dict)

    def __post_init__(self) -> None:
        unknown = set(self.offsets).difference(_CLAIM_FIELDS)
        if unknown:
            raise ValueError(f"unknown claim offsets: {sorted(unknown)}")
        for name in _CLAIM_FIELDS:
            present = getattr(self, name) is not None
            if present != (name in self.offsets):
                raise ValueError(f"claim and offset presence disagree for {name}")
        object.__setattr__(self, "offsets", MappingProxyType(dict(self.offsets)))

    def __getitem__(self, field_name: str) -> Any:
        if field_name not in _CLAIM_FIELDS:
            raise KeyError(field_name)
        return getattr(self, field_name)

    def get(self, field_name: str, default: Any = None) -> Any:
        try:
            return self[field_name]
        except KeyError:
            return default

    @property
    def has_explicit_claims(self) -> bool:
        return any(getattr(self, name) is not None for name in _CLAIM_FIELDS)


@dataclass(frozen=True)
class LegacyPregameRecord:
    """One matched session message and its conservative extraction result."""

    game_id: str
    scheduled_first_pitch: datetime
    generated_at: datetime
    role: str
    phase: str | None
    source_text: str
    source_hash: str
    source_line_number: int
    record_type: str
    claims: LegacyClaimSet
    eligible: bool
    selected: bool
    exclusion_reasons: tuple[str, ...]

    @property
    def created_at(self) -> datetime:
        return self.generated_at

    @property
    def source_sha256(self) -> str:
        return self.source_hash

    @property
    def exclusion_reason_codes(self) -> tuple[str, ...]:
        return self.exclusion_reasons

    @property
    def starter_ip(self) -> Any | None:
        return self.claims.starter_ip

    @property
    def probabilities(self) -> Any | None:
        return self.claims.probabilities

    @property
    def score_range(self) -> ScoreRangeClaim | None:
        return self.claims.score_range


@dataclass(frozen=True)
class _SessionMessage:
    role: str
    created_at: datetime
    text: str
    line_number: int
    record_type: str


def _contains_counterfactual_or_postgame(text: str) -> bool:
    if _COUNTERFACTUAL_OR_POSTGAME.search(text):
        return True

    for marker in _FINAL_SCORE_MARKER.finditer(text):
        prefix = text[max(0, marker.start() - 96) : marker.start()]
        suffix = text[marker.end() : marker.end() + 96]
        clause_prefix = re.split(r"[\n.!?;]", prefix)[-1]
        clause_suffix = re.split(r"[\n.!?;]", suffix)[0]
        if _SCORE_ACTUAL_CONTEXT.search(clause_prefix + clause_suffix):
            return True
        if _SCORE_PROJECTION_CONTEXT.search(clause_prefix):
            continue
        return True
    return False


def extract_pregame_candidates(
    session_path: str | os.PathLike[str],
    schedule: Any,
) -> list[LegacyPregameRecord]:
    """Stream a local session and select the best eligible claim per game."""

    games = _coerce_schedule(schedule)
    records: list[LegacyPregameRecord] = []
    for message in _stream_session_messages(Path(session_path)):
        matches = tuple(
            (game, conflict)
            for game in games
            if (identity := _message_game_identity(message.text, game))[0]
            for conflict in (identity[1],)
        )
        if not matches:
            matches = tuple(
                (game, True)
                for game in games
                if _message_is_candidate_identity_conflict(message.text, game)
            )
            if not matches:
                continue
        if len(matches) > 1:
            game_ids = ", ".join(sorted(game.game_id for game, _ in matches))
            raise LegacyExtractionError(
                "ambiguous_game_match",
                f"message matches multiple scheduled games: {game_ids}",
                line_number=message.line_number,
            )
        game, identity_conflict = matches[0]
        phase, phase_reasons = _parse_phase(message.text)
        claims, claim_reasons = _parse_claims(message.text, game)
        reasons: list[str] = []
        if identity_conflict:
            reasons.append("conflicting_game_identity")
        if message.role != "assistant":
            reasons.append("non_assistant_role")
        if message.created_at >= game.first_pitch:
            reasons.append("post_first_pitch")
        if _contains_counterfactual_or_postgame(message.text):
            reasons.append("counterfactual_postgame")
        reasons.extend(phase_reasons)
        reasons.extend(claim_reasons)
        if not claims.has_explicit_claims:
            reasons.append("no_explicit_claims")
        reasons = list(dict.fromkeys(reasons))
        records.append(
            LegacyPregameRecord(
                game_id=game.game_id,
                scheduled_first_pitch=game.first_pitch,
                generated_at=message.created_at,
                role=message.role,
                phase=phase,
                source_text=message.text,
                source_hash="sha256:"
                + hashlib.sha256(message.text.encode("utf-8")).hexdigest(),
                source_line_number=message.line_number,
                record_type=message.record_type,
                claims=claims,
                eligible=not reasons,
                selected=False,
                exclusion_reasons=tuple(reasons),
            )
        )

    selected_indexes: set[int] = set()
    for game in games:
        eligible = [
            (index, record)
            for index, record in enumerate(records)
            if record.game_id == game.game_id and record.eligible
        ]
        if not eligible:
            continue
        selected_indexes.add(
            max(
                eligible,
                key=lambda item: (
                    _PHASE_PRIORITY[item[1].phase],
                    item[1].generated_at,
                    item[1].source_line_number,
                ),
            )[0]
        )
    return [
        replace(record, selected=True) if index in selected_indexes else record
        for index, record in enumerate(records)
    ]


def _coerce_schedule(schedule: Any) -> tuple[ScheduleRecord, ...]:
    try:
        if isinstance(schedule, Mapping) and "result" in schedule:
            rows: Sequence[Any] = normalize_schedule(schedule)
        elif isinstance(schedule, Mapping) and "games" in schedule:
            rows = schedule["games"]
        else:
            rows = schedule
    except (TypeError, ValueError) as error:
        raise LegacyExtractionError("invalid_schedule", str(error)) from error
    if isinstance(rows, (str, bytes)) or not isinstance(rows, Sequence):
        raise LegacyExtractionError(
            "invalid_schedule", "schedule must be a bounded sequence"
        )
    if not 1 <= len(rows) <= MAX_SCHEDULE_GAMES:
        raise LegacyExtractionError(
            "invalid_schedule", "schedule game count is out of bounds"
        )
    result: list[ScheduleRecord] = []
    for raw in rows:
        if isinstance(raw, ScheduleRecord):
            game = raw
        elif isinstance(raw, Mapping):
            game = _schedule_record_from_mapping(raw)
        else:
            raise LegacyExtractionError(
                "invalid_schedule", "schedule row has an unsupported type"
            )
        if (
            game.first_pitch.tzinfo is None
            or game.first_pitch.utcoffset() is None
        ):
            raise LegacyExtractionError(
                "invalid_schedule_timestamp",
                f"{game.game_id} first pitch is not timezone-aware",
            )
        first_pitch = game.first_pitch.astimezone(KST)
        if not game.game_id or not game.away_team_id or not game.home_team_id:
            raise LegacyExtractionError(
                "invalid_schedule", "schedule identity fields must not be empty"
            )
        if game.away_team_id == game.home_team_id:
            raise LegacyExtractionError(
                "invalid_schedule", "scheduled teams must be distinct"
            )
        result.append(replace(game, game_date=first_pitch.date(), first_pitch=first_pitch))
    game_ids = [game.game_id for game in result]
    if len(game_ids) != len(set(game_ids)):
        raise LegacyExtractionError("invalid_schedule", "duplicate stable game ID")
    return tuple(sorted(result, key=lambda game: (game.first_pitch, game.game_id)))


def _schedule_record_from_mapping(raw: Mapping[str, Any]) -> ScheduleRecord:
    required = ("game_id", "away_team_id", "home_team_id")
    if any(type(raw.get(name)) is not str or not raw[name] for name in required):
        raise LegacyExtractionError(
            "invalid_schedule", "schedule row identity fields are invalid"
        )
    timestamp = raw.get("scheduled_first_pitch", raw.get("first_pitch"))
    first_pitch = _parse_session_timestamp(timestamp, line_number=None)
    source_game_id = raw.get("source_game_id", raw["game_id"])
    venue = raw.get("venue")
    official_status = raw.get("official_status", "scheduled")
    if type(source_game_id) is not str or not source_game_id:
        raise LegacyExtractionError("invalid_schedule", "source game ID is invalid")
    if venue is not None and type(venue) is not str:
        raise LegacyExtractionError("invalid_schedule", "venue is invalid")
    if type(official_status) is not str or not official_status:
        raise LegacyExtractionError("invalid_schedule", "official status is invalid")
    return ScheduleRecord(
        raw["game_id"],
        source_game_id,
        first_pitch.date(),
        raw["away_team_id"],
        raw["home_team_id"],
        venue,
        first_pitch,
        official_status,
    )


def _stream_session_messages(path: Path) -> Iterator[_SessionMessage]:
    accepted = 0
    try:
        session = path.open("rb")
    except OSError as error:
        raise LegacyExtractionError("session_open_failed", str(error)) from error
    with session:
        line_number = 0
        while True:
            line = session.readline(MAX_SESSION_LINE_BYTES + 1)
            if not line:
                break
            line_number += 1
            if len(line) > MAX_SESSION_LINE_BYTES:
                raise LegacyExtractionError(
                    "session_line_too_large",
                    f"line exceeds {MAX_SESSION_LINE_BYTES} bytes",
                    line_number=line_number,
                )
            if not line.strip():
                continue
            try:
                decoded = line.decode("utf-8")
                record = json.loads(decoded, object_pairs_hook=_unique_json_object)
            except (UnicodeDecodeError, json.JSONDecodeError, _DuplicateJsonKey) as error:
                raise LegacyExtractionError(
                    "malformed_session_json", str(error), line_number=line_number
                ) from error
            if type(record) is not dict:
                raise LegacyExtractionError(
                    "malformed_session_envelope",
                    "top-level JSON value must be an object",
                    line_number=line_number,
                )
            message = _adapt_session_message(record, line_number)
            if message is None:
                continue
            accepted += 1
            if accepted > MAX_SESSION_MESSAGES:
                raise LegacyExtractionError(
                    "session_message_limit_exceeded",
                    f"session contains more than {MAX_SESSION_MESSAGES} messages",
                    line_number=line_number,
                )
            yield message


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateJsonKey(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _adapt_session_message(
    record: dict[str, Any], line_number: int
) -> _SessionMessage | None:
    record_type = record.get("type")
    role: Any
    text: str
    if record_type == "response_item":
        payload = record.get("payload")
        if type(payload) is not dict or payload.get("type") != "message":
            return None
        role = payload.get("role")
        content = payload.get("content")
        if type(role) is not str or type(content) is not list:
            raise LegacyExtractionError(
                "malformed_session_envelope",
                "response message role/content is invalid",
                line_number=line_number,
            )
        if len(content) > MAX_CONTENT_PARTS:
            raise LegacyExtractionError(
                "malformed_session_envelope",
                "response message has too many content parts",
                line_number=line_number,
            )
        parts = []
        for part in content:
            if type(part) is not dict or part.get("type") not in {
                "input_text",
                "output_text",
            }:
                continue
            if type(part.get("text")) is not str:
                raise LegacyExtractionError(
                    "malformed_session_envelope",
                    "plain-text content part is invalid",
                    line_number=line_number,
                )
            parts.append(part["text"])
        if not parts:
            return None
        text = "\n".join(parts)
    elif record_type == "event_msg":
        payload = record.get("payload")
        if type(payload) is not dict or payload.get("type") != "user_message":
            return None
        role = "user"
        text = payload.get("message")
        if type(text) is not str:
            raise LegacyExtractionError(
                "malformed_session_envelope",
                "event user message text is invalid",
                line_number=line_number,
            )
    elif record_type == "message":
        role = record.get("role")
        text = record.get("content")
        if type(role) is not str or type(text) is not str:
            raise LegacyExtractionError(
                "malformed_session_envelope",
                "simple message role/content is invalid",
                line_number=line_number,
            )
    else:
        return None
    if role not in {"user", "assistant"}:
        return None
    if not text or len(text) > MAX_MESSAGE_CHARS:
        raise LegacyExtractionError(
            "malformed_session_envelope",
            "message text is empty or exceeds the character bound",
            line_number=line_number,
        )
    raw_timestamps = [
        record[key] for key in ("created_at", "timestamp") if key in record
    ]
    if not raw_timestamps:
        raise LegacyExtractionError(
            "invalid_session_timestamp",
            "message has no created_at/timestamp",
            line_number=line_number,
        )
    timestamps = [
        _parse_session_timestamp(value, line_number=line_number)
        for value in raw_timestamps
    ]
    if any(value != timestamps[0] for value in timestamps[1:]):
        raise LegacyExtractionError(
            "invalid_session_timestamp",
            "created_at and timestamp disagree",
            line_number=line_number,
        )
    return _SessionMessage(role, timestamps[0], text, line_number, record_type)


def _parse_session_timestamp(value: Any, *, line_number: int | None) -> datetime:
    if type(value) is not str or not 1 <= len(value) <= 64:
        raise LegacyExtractionError(
            "invalid_session_timestamp",
            "timestamp must be bounded ISO-8601 text",
            line_number=line_number,
        )
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise LegacyExtractionError(
            "invalid_session_timestamp",
            "timestamp is not valid ISO-8601",
            line_number=line_number,
        ) from error
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise LegacyExtractionError(
            "invalid_session_timestamp",
            "timestamp must include an explicit UTC offset",
            line_number=line_number,
        )
    return parsed.astimezone(KST)


def _message_game_identity(
    text: str, game: ScheduleRecord
) -> tuple[bool, bool]:
    exact_game_id = _contains_token(text, game.game_id) or _contains_token(
        text, game.source_game_id
    )
    explicit_dates, invalid_date = _explicit_message_dates(
        text,
        game.game_date.year,
        (game.game_id, game.source_game_id),
    )
    explicit_matchups = _primary_message_matchups(text)
    scheduled_teams = frozenset((game.away_team_id, game.home_team_id))
    matching_matchup = any(
        teams == scheduled_teams for teams, _ in explicit_matchups
    )
    conflict = (
        invalid_date
        or any(value != game.game_date for value in explicit_dates)
        or any(teams != scheduled_teams for teams, _ in explicit_matchups)
    )
    if exact_game_id:
        return True, conflict
    if matching_matchup and game.game_date in explicit_dates:
        return True, conflict
    return False, False


def _message_is_candidate_identity_conflict(
    text: str, game: ScheduleRecord
) -> bool:
    explicit_matchups = _primary_message_matchups(text)
    scheduled_teams = frozenset((game.away_team_id, game.home_team_id))
    if not any(teams == scheduled_teams for teams, _ in explicit_matchups):
        return False
    explicit_dates, invalid_date = _explicit_message_dates(
        text,
        game.game_date.year,
        (game.game_id, game.source_game_id),
    )
    return invalid_date or bool(explicit_dates) and game.game_date not in explicit_dates


def _explicit_message_dates(
    text: str,
    default_year: int,
    identity_tokens: Sequence[str],
) -> tuple[frozenset[date], bool]:
    mentions: list[tuple[date | None, int, int]] = []
    patterns = (
        re.compile(
            r"(?<!\d)(?P<year>\d{4})[-.](?P<month>\d{1,2})[-.]"
            r"(?P<day>\d{1,2})(?!\d)"
        ),
        re.compile(
            r"(?<![A-Za-z0-9])(?P<year>\d{4})(?P<month>\d{2})"
            r"(?P<day>\d{2})(?![A-Za-z0-9])"
        ),
        re.compile(
            r"(?<!\d)(?P<year>\d{4})년\s*(?P<month>\d{1,2})월\s*"
            r"(?P<day>\d{1,2})일"
        ),
    )
    full_spans: list[tuple[int, int]] = []
    for pattern in patterns:
        for match in pattern.finditer(text):
            full_spans.append(match.span())
            try:
                value = date(
                    int(match.group("year")),
                    int(match.group("month")),
                    int(match.group("day")),
                )
            except ValueError:
                value = None
            mentions.append((value, match.start(), match.end()))
    short_patterns = (
        re.compile(r"(?<!\d)(?P<month>\d{1,2})/(?P<day>\d{1,2})(?!\d)"),
        re.compile(r"(?<!\d)(?P<month>\d{1,2})월\s*(?P<day>\d{1,2})일"),
    )
    for pattern in short_patterns:
        for match in pattern.finditer(text):
            if any(
                start <= match.start() and match.end() <= end
                for start, end in full_spans
            ):
                continue
            try:
                value = date(
                    default_year,
                    int(match.group("month")),
                    int(match.group("day")),
                )
            except ValueError:
                value = None
            mentions.append((value, match.start(), match.end()))

    anchors = _identity_anchor_spans(text, identity_tokens)
    tied = [
        mention
        for mention in mentions
        if any(_date_is_tied_to_anchor(text, mention[1:], anchor) for anchor in anchors)
    ]
    return (
        frozenset(value for value, _, _ in tied if value is not None),
        any(value is None for value, _, _ in tied),
    )


def _identity_anchor_spans(
    text: str, identity_tokens: Sequence[str]
) -> tuple[tuple[int, int], ...]:
    spans = [span for _, span in _primary_message_matchups(text)]
    for token in dict.fromkeys(identity_tokens):
        spans.extend(
            match.span()
            for match in re.finditer(
                rf"(?<![A-Za-z0-9]){re.escape(token)}(?![A-Za-z0-9])",
                text,
                re.IGNORECASE,
            )
        )
    return tuple(dict.fromkeys(spans))


def _date_is_tied_to_anchor(
    text: str,
    date_span: tuple[int, int],
    anchor_span: tuple[int, int],
) -> bool:
    date_start, date_end = date_span
    anchor_start, anchor_end = anchor_span
    if date_start < anchor_end and anchor_start < date_end:
        return True
    if date_end <= anchor_start:
        between = text[date_end:anchor_start]
    elif anchor_end <= date_start:
        between = text[anchor_end:date_start]
    else:
        return True
    if "\n" in between:
        date_line_start = text.rfind("\n", 0, date_start) + 1
        date_line_end = text.find("\n", date_end)
        if date_line_end < 0:
            date_line_end = len(text)
        line_prefix = text[date_line_start:date_start].strip()
        if (
            line_prefix
            and re.fullmatch(r"#{1,6}", line_prefix) is None
        ) or text[date_end:date_line_end].strip():
            return False
        next_line_start = date_line_end + 1
        label_bridge = text[next_line_start:anchor_start]
        label = _PRIMARY_MATCHUP_LABEL.match(label_bridge)
        if label is not None and not label_bridge[label.end() :].strip():
            return True
    return re.fullmatch(r"[\s|,:;()\[\].-]{0,48}", between) is not None


def _primary_message_matchups(
    text: str,
) -> tuple[tuple[frozenset[str], tuple[int, int]], ...]:
    lines = _identity_lines(text)
    result = []
    for index, (line_start, line) in enumerate(lines):
        if _CONTEXT_MATCHUP_LABEL.match(line):
            continue
        matches = _matchups_in_segment(line, line_start)
        if not matches:
            continue
        labeled = _PRIMARY_MATCHUP_LABEL.match(line) is not None
        near_start = index < 8 and (
            _HEADER_DATE.search(line) is not None
            or _preceded_by_date_header(lines, index)
        )
        if labeled or near_start:
            result.extend(matches)
    return tuple(result)


def _identity_lines(text: str) -> tuple[tuple[int, str], ...]:
    result = []
    offset = 0
    for raw_line in text.splitlines(keepends=True):
        line = raw_line.rstrip("\r\n")
        result.append((offset, line))
        offset += len(raw_line)
    if not result:
        return ((0, text),)
    return tuple(result)


def _preceded_by_date_header(
    lines: Sequence[tuple[int, str]], index: int
) -> bool:
    for _, previous in reversed(lines[:index]):
        if not previous.strip():
            continue
        cleaned = re.sub(r"^\s*#{1,6}\s*", "", previous).strip()
        return _HEADER_DATE.fullmatch(cleaned) is not None
    return False


def _matchups_in_segment(
    segment: str, base_offset: int
) -> tuple[tuple[frozenset[str], tuple[int, int]], ...]:
    result = []
    occupied: list[tuple[int, int]] = []
    for pattern in _IDENTITY_MATCHUPS:
        for match in pattern.finditer(segment):
            if any(
                start <= match.start() and match.end() <= end
                for start, end in occupied
            ):
                continue
            away = _IDENTITY_ALIASES[" ".join(match.group("away").casefold().split())]
            home = _IDENTITY_ALIASES[" ".join(match.group("home").casefold().split())]
            local_span = match.span()
            occupied.append(local_span)
            span = (base_offset + match.start(), base_offset + match.end())
            result.append((frozenset((away, home)), span))
    return tuple(result)


def _contains_token(text: str, token: str) -> bool:
    return re.search(
        rf"(?<![A-Za-z0-9]){re.escape(token)}(?![A-Za-z0-9])",
        text,
        re.IGNORECASE,
    ) is not None


def _team_aliases(team_id: str) -> tuple[str, ...]:
    aliases = TEAM_MESSAGE_ALIASES.get(team_id, (team_id,))
    return tuple(dict.fromkeys((team_id, *aliases)))


def _parse_phase(text: str) -> tuple[str | None, tuple[str, ...]]:
    labeled = {
        _normalize_phase(match.group("phase"))
        for match in re.finditer(
            r"\bphase\s*[:=]\s*(?P<phase>pre[- ]?lineup|confirmed|final)\b",
            text,
            re.IGNORECASE,
        )
    }
    if len(labeled) > 1:
        return None, ("ambiguous_phase",)
    if labeled:
        return next(iter(labeled)), ()
    inferred = set()
    if re.search(r"\bpre[- ]?lineup\b|라인업\s*전", text, re.IGNORECASE):
        inferred.add("prelineup")
    if re.search(r"\bconfirmed[- ]lineup\b|라인업\s*확정", text, re.IGNORECASE):
        inferred.add("confirmed")
    if re.search(r"\bfinal\s+(?:pregame|analysis)\b|최종\s*분석", text, re.IGNORECASE):
        inferred.add("final")
    if len(inferred) > 1:
        return None, ("ambiguous_phase",)
    if not inferred:
        return None, ("missing_phase",)
    return next(iter(inferred)), ()


def _normalize_phase(value: str) -> str:
    normalized = re.sub(r"[- ]", "", value.casefold())
    return "prelineup" if normalized == "prelineup" else normalized


def _parse_claims(
    text: str, game: ScheduleRecord
) -> tuple[LegacyClaimSet, tuple[str, ...]]:
    issues: list[str] = []
    offsets: dict[str, SourceOffset] = {}
    team_pattern, aliases = _team_pattern(game)

    side_matches = []
    raw_side_matches = []
    side_label = r"(?:side|pick|winner|selection|사이드|픽|선택)"
    side_pattern = re.compile(
        rf"\b{side_label}\s*[:=]\s*"
        rf"(?P<team>{team_pattern})",
        re.IGNORECASE,
    )
    for match in side_pattern.finditer(text):
        team_id = _canonical_team(match.group("team"), aliases)
        raw_side_matches.append((team_id, match.start(), match.end()))
        if _claim_mention_is_rejected(text, match.start(), match.end()):
            continue
        side_matches.append((team_id, match.start(), match.end()))
    side, side_span = _unique_claim("side", side_matches, issues)
    if (
        side is None
        and not raw_side_matches
        and not _has_absent_labeled_entity(text, side_label)
        and re.search(rf"\b{side_label}\s*[:=]", text, re.IGNORECASE)
    ):
        issues.append("malformed_claim:side")
    _store_offset(offsets, "side", side_span, text)

    handicap_matches = []
    raw_handicap_matches = []
    handicap_pattern = re.compile(
        rf"(?:\b(?:handicap|run\s*line)\s*[:=]\s*)?"
        rf"(?P<team>{team_pattern})\s*(?P<line>[+-]1\.5)(?!\d)",
        re.IGNORECASE,
    )
    for match in handicap_pattern.finditer(text):
        value = HandicapClaim(
            _canonical_team(match.group("team"), aliases),
            float(match.group("line")),
        )
        raw_handicap_matches.append((value, match.start(), match.end()))
        if _claim_mention_is_rejected(text, match.start(), match.end()):
            continue
        handicap_matches.append((value, match.start(), match.end()))
    handicap, handicap_span = _unique_claim(
        "handicap", handicap_matches, issues
    )
    if handicap is None and not raw_handicap_matches and re.search(
        r"\b(?:handicap|run\s*line)\s*[:=]", text, re.IGNORECASE
    ):
        issues.append("malformed_claim:handicap")
    _store_offset(offsets, "handicap", handicap_span, text)

    full_game_matches, full_game_rejected = _total_claim_matches(
        text, first_five=False
    )
    full_game_total, full_game_span = _unique_claim(
        "full_game_total", full_game_matches, issues
    )
    if (
        full_game_total is None
        and not full_game_matches
        and not full_game_rejected
        and _has_full_game_total_label(text)
    ):
        issues.append("malformed_claim:full_game_total")
    _store_offset(offsets, "full_game_total", full_game_span, text)

    first_five_matches, first_five_rejected = _total_claim_matches(
        text, first_five=True
    )
    first_five_total, first_five_span = _unique_claim(
        "first_five_total", first_five_matches, issues
    )
    if (
        first_five_total is None
        and not first_five_matches
        and not first_five_rejected
        and re.search(
            r"\b(?:F5|first[- ]five(?:\s+total)?)\s*[:=]|(?:5이닝|전반\s*5이닝)\s*[:=]",
            text,
            re.IGNORECASE,
        )
    ):
        issues.append("malformed_claim:first_five_total")
    _store_offset(offsets, "first_five_total", first_five_span, text)

    score, score_span, score_issue = _parse_score(text, game, team_pattern, aliases)
    if score_issue is not None:
        issues.append(score_issue)
    _store_offset(offsets, "score", score_span, text)

    score_range, range_span, range_issue = _parse_score_range(
        text, game, team_pattern, aliases
    )
    if range_issue is not None:
        issues.append(range_issue)
    _store_offset(offsets, "score_range", range_span, text)

    vulnerable_starter, starter_span, starter_issue = _parse_vulnerable_starter(
        text, team_pattern, aliases
    )
    if starter_issue is not None:
        issues.append(starter_issue)
    _store_offset(offsets, "vulnerable_starter", starter_span, text)

    bullpen, bullpen_span, bullpen_issue = _parse_bullpen(
        text, team_pattern, aliases
    )
    if bullpen_issue is not None:
        issues.append(bullpen_issue)
    _store_offset(offsets, "bullpen", bullpen_span, text)

    timing, timing_span, timing_issue = _parse_timing(text, bullpen_span)
    if timing_issue is not None:
        issues.append(timing_issue)
    _store_offset(offsets, "timing", timing_span, text)

    claims = LegacyClaimSet(
        side=side,
        handicap=handicap,
        full_game_total=full_game_total,
        first_five_total=first_five_total,
        score=score,
        score_range=score_range,
        vulnerable_starter=vulnerable_starter,
        bullpen=bullpen,
        timing=timing,
        starter_ip=None,
        probabilities=None,
        offsets=offsets,
    )
    return claims, tuple(dict.fromkeys(issues))


def _team_pattern(
    game: ScheduleRecord,
) -> tuple[str, Mapping[str, str]]:
    aliases: dict[str, str] = {}
    for team_id in (game.away_team_id, game.home_team_id):
        for alias in _team_aliases(team_id):
            key = " ".join(alias.casefold().split())
            previous = aliases.get(key)
            if previous is not None and previous != team_id:
                raise LegacyExtractionError(
                    "invalid_schedule", "team aliases are ambiguous"
                )
            aliases[key] = team_id
    alternatives = sorted(aliases, key=lambda value: (-len(value), value))
    token = r"(?<![A-Za-z0-9])(?:" + "|".join(
        re.escape(alias) for alias in alternatives
    ) + r")(?![A-Za-z0-9])"
    return token, MappingProxyType(aliases)


def _canonical_team(value: str, aliases: Mapping[str, str]) -> str:
    key = " ".join(value.casefold().split())
    return aliases[key]


def _unique_claim(
    field_name: str,
    matches: Sequence[tuple[Any, int, int]],
    issues: list[str],
) -> tuple[Any | None, tuple[int, int] | None]:
    unique: dict[Any, tuple[int, int]] = {}
    for value, start, end in matches:
        unique.setdefault(value, (start, end))
    if len(unique) > 1:
        issues.append(f"ambiguous_claim:{field_name}")
        return None, None
    if not unique:
        return None, None
    value, span = next(iter(unique.items()))
    return value, span


def _store_offset(
    offsets: dict[str, SourceOffset],
    field_name: str,
    span: tuple[int, int] | None,
    text: str,
) -> None:
    if span is None:
        return
    start, end = span
    offsets[field_name] = SourceOffset(start, end, text[start:end])


def _claim_mention_is_rejected(text: str, start: int, end: int) -> bool:
    clause_start = max(
        (text.rfind(delimiter, 0, start) for delimiter in ("\n", ".", ";")),
        default=-1,
    )
    following_delimiters = [
        position
        for delimiter in ("\n", ".", ";")
        if (position := text.find(delimiter, end)) >= 0
    ]
    clause_end = min(following_delimiters, default=len(text))
    prefix = text[max(clause_start + 1, start - 48) : start]
    suffix = text[end : min(clause_end, end + 48)]
    mention = text[start:end]
    english_prefix = re.search(
        r"(?:\bavoid|\bskip|\bfade|\bpass\s+on|"
        r"\b(?:do\s+not|don't)(?:\s+(?:take|play|select|pick|bet|"
        r"recommend|use|name|project))?|"
        r"\b(?:do|does|did|will|would|can|could|is|are|was|were)\s+not|"
        r"\bnot\s+(?:expected\s+to|taking|playing|selecting|betting|"
        r"recommending|using)|\bunlikely\s+to|\bnot|\bno)\s*$",
        prefix,
        re.IGNORECASE,
    )
    korean_prefix = re.search(
        r"(?:피(?:하|한|해)|제외|거르|배제|선택하지\s*않|추천하지\s*않|"
        r"(?:베팅|배팅)하지\s*않)\S*\s*$",
        prefix,
    )
    english_suffix = re.match(
        r"\s*(?:(?:should\s+be\s+)?(?:avoided|skipped|excluded)|"
        r"(?:is\s+)?not\s+(?:recommended|advised|a\s+play)|"
        r"should\s+not\s+be\s+(?:bet|played|taken))\b",
        suffix,
        re.IGNORECASE,
    )
    korean_suffix = re.match(
        r"\s*(?:은|는|을|를)?\s*(?:피(?:하|한|해)|제외|거르|배제|"
        r"선택하지|추천하지|(?:베팅|배팅)하지|가지\s*않|안\s*간|"
        r"(?:추가|더)?(?:하|되)?지\s*않|아니|없|못)",
        suffix,
    )
    internal_suffix = re.search(
        r"(?:\b(?:is|are|was|were)\s+not\s+"
        r"(?:recommended|advised|a\s+play)|"
        r"(?:은|는|을|를)?\s*(?:추천하지|선택하지|제외|미정))\s*$",
        mention,
        re.IGNORECASE,
    )
    return any(
        (
            english_prefix,
            korean_prefix,
            english_suffix,
            korean_suffix,
            internal_suffix,
        )
    )


def _total_claim_matches(
    text: str, *, first_five: bool
) -> tuple[list[tuple[TotalClaim, int, int]], bool]:
    if first_five:
        labels = r"(?:F5|first[- ]five(?:\s+total)?|5이닝|전반\s*5이닝)"
    else:
        labels = r"(?:full[- ]game\s+total|full\s+total|game\s+total|U/O|O/U|total|경기\s*총점|전체\s*총점)"
    pattern = re.compile(
        rf"(?P<label>{labels})\s*[:=]\s*"
        rf"(?P<direction>over|under|[OU]|오버|언더)\s*"
        rf"(?P<threshold>{_NUMBER})",
        re.IGNORECASE,
    )
    result = []
    saw_rejected = False
    for match in pattern.finditer(text):
        if not first_five and match.group("label").casefold() == "total":
            prefix = text[max(0, match.start() - 24) : match.start()]
            if re.search(r"F5|first[- ]five", prefix, re.IGNORECASE):
                continue
        threshold = float(match.group("threshold"))
        if not 0 <= threshold <= 30:
            continue
        if _claim_mention_is_rejected(text, match.start(), match.end()):
            saw_rejected = True
            continue
        direction = _normalize_direction(match.group("direction"))
        result.append((TotalClaim(direction, threshold), match.start(), match.end()))
    return result, saw_rejected


def _normalize_direction(value: str) -> str:
    normalized = value.casefold()
    return "over" if normalized in {"over", "o", "오버"} else "under"


def _has_full_game_total_label(text: str) -> bool:
    for match in re.finditer(
        r"\b(?:full[- ]game\s+total|full\s+total|game\s+total|U/O|O/U|total)\s*[:=]|(?:경기\s*총점|전체\s*총점)\s*[:=]",
        text,
        re.IGNORECASE,
    ):
        if match.group(0).casefold().lstrip().startswith("total"):
            prefix = text[max(0, match.start() - 24) : match.start()]
            if re.search(r"F5|first[- ]five", prefix, re.IGNORECASE):
                continue
        return True
    return False


def _parse_score_range(
    text: str,
    game: ScheduleRecord,
    team_pattern: str,
    aliases: Mapping[str, str],
) -> tuple[ScoreRangeClaim | None, tuple[int, int] | None, str | None]:
    labels = tuple(
        re.finditer(r"\bscore\s+range\s*[:=]|점수\s*범위\s*[:=]", text, re.IGNORECASE)
    )
    if not labels:
        return None, None, None
    parsed = []
    malformed = False
    team_value_pattern = re.compile(
        rf"(?P<team>{team_pattern})\s*(?P<lower>\d{{1,2}})\s*[-~]\s*(?P<upper>\d{{1,2}})",
        re.IGNORECASE,
    )
    for label in labels:
        if _claim_mention_is_rejected(text, label.start(), label.end()):
            continue
        line_end = _field_end(text, label.end())
        body = text[label.end() : line_end]
        ranges: dict[str, tuple[int, int]] = {}
        last_end = label.end()
        local_malformed = False
        for match in team_value_pattern.finditer(body):
            team_id = _canonical_team(match.group("team"), aliases)
            value = (int(match.group("lower")), int(match.group("upper")))
            if value[0] > value[1] or (team_id in ranges and ranges[team_id] != value):
                local_malformed = True
            ranges[team_id] = value
            last_end = label.end() + match.end()
        expected = (game.away_team_id, game.home_team_id)
        if local_malformed or set(ranges) != set(expected):
            malformed = True
            continue
        value = ScoreRangeClaim(
            tuple((team_id, *ranges[team_id]) for team_id in expected)
        )
        if _claim_mention_is_rejected(text, label.start(), last_end):
            continue
        parsed.append((value, label.start(), last_end))
    issues: list[str] = []
    value, span = _unique_claim("score_range", parsed, issues)
    if issues:
        return None, None, issues[0]
    if value is None and malformed:
        return None, None, "malformed_claim:score_range"
    return value, span, None


def _parse_score(
    text: str,
    game: ScheduleRecord,
    team_pattern: str,
    aliases: Mapping[str, str],
) -> tuple[ScoreClaim | None, tuple[int, int] | None, str | None]:
    labels = tuple(
        match
        for match in re.finditer(
            r"\b(?:(?:projected|predicted|expected|forecast(?:ed)?)\s+)?"
            r"(?:final\s+)?score(?!\s+range)\s*[:=]"
            r"|(?:예상|예측|전망)\s*(?:최종\s*)?(?:스코어|점수)\s*[:=]"
            r"|최종\s*(?:스코어|점수)\s*[:=]",
            text,
            re.IGNORECASE,
        )
    )
    if not labels:
        return None, None, None
    parsed = []
    malformed = False
    team_value_pattern = re.compile(
        rf"(?P<team>{team_pattern})\s*(?P<runs>\d{{1,2}})(?!\s*[-~]\s*\d)",
        re.IGNORECASE,
    )
    for label in labels:
        if _claim_mention_is_rejected(text, label.start(), label.end()):
            continue
        line_end = _field_end(text, label.end())
        body = text[label.end() : line_end]
        scores: dict[str, int] = {}
        last_end = label.end()
        local_malformed = False
        for match in team_value_pattern.finditer(body):
            team_id = _canonical_team(match.group("team"), aliases)
            runs = int(match.group("runs"))
            if team_id in scores and scores[team_id] != runs:
                local_malformed = True
            scores[team_id] = runs
            last_end = label.end() + match.end()
        expected = (game.away_team_id, game.home_team_id)
        if local_malformed or set(scores) != set(expected):
            malformed = True
            continue
        value = ScoreClaim(tuple((team_id, scores[team_id]) for team_id in expected))
        if _claim_mention_is_rejected(text, label.start(), last_end):
            continue
        parsed.append((value, label.start(), last_end))
    issues: list[str] = []
    value, span = _unique_claim("score", parsed, issues)
    if issues:
        return None, None, issues[0]
    if value is None and malformed:
        return None, None, "malformed_claim:score"
    return value, span, None


def _parse_vulnerable_starter(
    text: str,
    team_pattern: str,
    aliases: Mapping[str, str],
) -> tuple[
    VulnerableStarterClaim | None,
    tuple[int, int] | None,
    str | None,
]:
    pattern = re.compile(
        r"(?:\bvulnerable\s+starter|취약\s*선발|불안\s*선발)\s*[:=]\s*"
        r"(?P<body>[^\n.;]{1,120})",
        re.IGNORECASE,
    )
    parsed = []
    malformed = False
    saw_absent = False
    saw_rejected = False
    team_suffix = re.compile(rf"\(\s*(?P<team>{team_pattern})\s*\)\s*$", re.IGNORECASE)
    for match in pattern.finditer(text):
        body = match.group("body").strip()
        if _is_absent_entity(body):
            saw_absent = True
            continue
        if _claim_mention_is_rejected(text, match.start(), match.end()):
            saw_rejected = True
            continue
        team_match = team_suffix.search(body)
        team_id = (
            _canonical_team(team_match.group("team"), aliases)
            if team_match is not None
            else None
        )
        name = body[: team_match.start()].strip() if team_match is not None else body
        if not name or len(name) > 100 or not any(character.isalpha() for character in name):
            malformed = True
            continue
        parsed.append(
            (
                VulnerableStarterClaim(name, team_id),
                match.start(),
                match.start("body") + len(match.group("body").rstrip()),
            )
        )
    issues: list[str] = []
    value, span = _unique_claim("vulnerable_starter", parsed, issues)
    if issues:
        return None, None, issues[0]
    if value is None and (
        malformed
        or (
            not saw_absent
            and not saw_rejected
            and re.search(
                r"\bvulnerable\s+starter\s*[:=]|(?:취약|불안)\s*선발\s*[:=]",
                text,
                re.IGNORECASE,
            )
        )
    ):
        return None, None, "malformed_claim:vulnerable_starter"
    return value, span, None


def _is_absent_entity(value: str) -> bool:
    normalized = " ".join(value.casefold().split())
    return re.fullmatch(
        r"(?:none|null|n\s*/?\s*a|not\s+(?:applicable|available)|"
        r"tbd|tba|unknown|to\s+be\s+(?:determined|announced)|"
        r"미정|추후\s*(?:결정|발표)|(?:결정|발표)\s*예정|"
        r"정보\s*없음|확인\s*불가|이용\s*불가|없음|없다|없습니다|"
        r"해당\s*없음)(?:\s*\([^()]+\))?",
        normalized,
    ) is not None


def _has_absent_labeled_entity(text: str, label_pattern: str) -> bool:
    pattern = re.compile(
        rf"\b(?:{label_pattern})\s*[:=]\s*(?P<value>[^\n.;]{{1,120}})",
        re.IGNORECASE,
    )
    return any(_is_absent_entity(match.group("value").strip()) for match in pattern.finditer(text))


def _parse_bullpen(
    text: str,
    team_pattern: str,
    aliases: Mapping[str, str],
) -> tuple[BullpenClaim | None, tuple[int, int] | None, str | None]:
    pattern = re.compile(
        r"(?:\bbullpen|불펜)\s*[:=]\s*(?P<body>[^\n.;]{1,160})",
        re.IGNORECASE,
    )
    parsed = []
    malformed = False
    saw_negated = False
    saw_absent = False
    add_pattern = re.compile(
        r"\b(?:adds?\s+runs?|allows?\s+runs?|weak|vulnerable)\b|"
        r"실점|취약|불안|무너",
        re.IGNORECASE,
    )
    suppress_pattern = re.compile(
        r"\b(?:suppresses?|holds?|strong)\b|억제|강함|막아",
        re.IGNORECASE,
    )
    for match in pattern.finditer(text):
        body = match.group("body")
        if _is_absent_entity(body.strip()):
            saw_absent = True
            continue
        if _claim_mention_is_rejected(text, match.start(), match.end()):
            saw_negated = True
            continue
        body_start = match.start("body")
        team_mentions = tuple(re.finditer(team_pattern, body, re.IGNORECASE))
        accepted_teams = tuple(
            team
            for team in team_mentions
            if not _claim_mention_is_rejected(
                text,
                body_start + team.start(),
                body_start + team.end(),
            )
        )
        team_ids = {
            _canonical_team(team.group(0), aliases) for team in accepted_teams
        }
        add_mentions = tuple(add_pattern.finditer(body))
        suppress_mentions = tuple(suppress_pattern.finditer(body))
        adds = any(
            not _claim_mention_is_rejected(
                text,
                body_start + effect.start(),
                body_start + effect.end(),
            )
            for effect in add_mentions
        )
        suppresses = any(
            not _claim_mention_is_rejected(
                text,
                body_start + effect.start(),
                body_start + effect.end(),
            )
            for effect in suppress_mentions
        )
        negated_effect = any(
            _claim_mention_is_rejected(
                text,
                body_start + effect.start(),
                body_start + effect.end(),
            )
            for effect in (*add_mentions, *suppress_mentions)
        )
        if team_mentions and not accepted_teams:
            saw_negated = True
            continue
        if len(team_ids) != 1 or (adds and suppresses):
            malformed = True
            continue
        if negated_effect and not adds and not suppresses:
            saw_negated = True
            continue
        effect = "adds" if adds else "suppresses" if suppresses else None
        parsed.append(
            (
                BullpenClaim(next(iter(team_ids)), effect),
                match.start(),
                match.start("body") + len(body.rstrip()),
            )
        )
    issues: list[str] = []
    value, span = _unique_claim("bullpen", parsed, issues)
    if issues:
        return None, None, issues[0]
    if value is None and malformed:
        return None, None, "malformed_claim:bullpen"
    if value is None and not saw_negated and not saw_absent and re.search(
        r"(?:\bbullpen|불펜)\s*[:=]", text, re.IGNORECASE
    ):
        return None, None, "malformed_claim:bullpen"
    return value, span, None


def _parse_timing(
    text: str,
    bullpen_span: tuple[int, int] | None,
) -> tuple[TimingClaim | None, tuple[int, int] | None, str | None]:
    band_matches: list[tuple[str, int, int]] = []
    explicit_band = re.compile(
        r"(?:\b(?:bullpen\s+)?timing|불펜\s*시점)\s*[:=]\s*"
        r"(?P<band>early|normal|late|초반|정상|후반)",
        re.IGNORECASE,
    )
    for match in explicit_band.finditer(text):
        if _claim_mention_is_rejected(text, match.start(), match.end()):
            continue
        band_matches.append(
            (_normalize_band(match.group("band")), match.start(), match.end())
        )
    if bullpen_span is not None:
        start, end = bullpen_span
        for match in re.finditer(
            r"\b(?P<band>early|normal|late)\b|(?P<band_ko>초반|정상|후반)",
            text[start:end],
            re.IGNORECASE,
        ):
            raw = match.group("band") or match.group("band_ko")
            absolute_start = start + match.start()
            absolute_end = start + match.end()
            if _claim_mention_is_rejected(text, absolute_start, absolute_end):
                continue
            band_matches.append(
                (_normalize_band(raw), absolute_start, absolute_end)
            )
    innings = []
    inning_pattern = re.compile(
        r"(?:\b(?:first\s+entry|bullpen\s+entry|entry)\s+inning\s*[:=]?\s*"
        r"(?P<inning>\d{1,2})\b|불펜\s*(?P<inning_ko>\d{1,2})회)",
        re.IGNORECASE,
    )
    for match in inning_pattern.finditer(text):
        if _claim_mention_is_rejected(text, match.start(), match.end()):
            continue
        raw = match.group("inning") or match.group("inning_ko")
        innings.append((int(raw), match.start(), match.end()))
    band_values = {value for value, _, _ in band_matches}
    inning_values = {value for value, _, _ in innings}
    if len(band_values) > 1 or len(inning_values) > 1:
        return None, None, "ambiguous_claim:timing"
    band = next(iter(band_values), None)
    inning = next(iter(inning_values), None)
    if inning is not None and not 1 <= inning <= 9:
        return None, None, "malformed_claim:timing"
    if band is not None and inning is not None:
        expected = "early" if inning <= 5 else "normal" if inning <= 7 else "late"
        if band != expected:
            return None, None, "ambiguous_claim:timing"
    matches = [*band_matches, *innings]
    if not matches:
        return None, None, None
    span = (min(item[1] for item in matches), max(item[2] for item in matches))
    return TimingClaim(band, inning), span, None


def _normalize_band(value: str) -> str:
    normalized = value.casefold()
    return {
        "early": "early",
        "normal": "normal",
        "late": "late",
        "초반": "early",
        "정상": "normal",
        "후반": "late",
    }[normalized]


def _field_end(text: str, start: int) -> int:
    candidates = [index for token in ("\n", ".", ";") if (index := text.find(token, start)) >= 0]
    return min(candidates) if candidates else len(text)


__all__ = [
    "BullpenClaim",
    "HandicapClaim",
    "LegacyClaimSet",
    "LegacyExtractionError",
    "LegacyPregameRecord",
    "ScoreClaim",
    "ScoreRangeClaim",
    "SourceOffset",
    "TimingClaim",
    "TotalClaim",
    "VulnerableStarterClaim",
    "extract_pregame_candidates",
]
