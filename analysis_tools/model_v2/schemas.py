"""Strict immutable artifact contracts for the KBO V2 model."""

from collections.abc import Mapping
from datetime import datetime, timedelta
from enum import Enum
from math import isfinite
import re
from types import MappingProxyType
from typing import Annotated, Any, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PlainSerializer,
    StringConstraints,
    ValidationInfo,
    model_validator,
)


class StrictArtifactModel(BaseModel):
    """Base for frozen artifact records with no undeclared fields."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        allow_inf_nan=False,
        validate_default=True,
    )

    def model_copy(
        self,
        *,
        update: Mapping[str, Any] | None = None,
        deep: bool = False,
    ) -> Self:
        """Use normal copy depth unless updates require validated reconstruction."""

        if update is None:
            return super().model_copy(deep=deep)
        data = self.model_dump(mode="python", round_trip=True)
        data.update(update)
        return type(self).model_validate(data)


StableId = Annotated[
    str,
    StringConstraints(
        strict=True,
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9](?:[A-Za-z0-9._:-]*[A-Za-z0-9])?$",
    ),
]
Sha256 = Annotated[
    str,
    StringConstraints(
        strict=True,
        pattern=r"^sha256:[0-9a-f]{64}$",
    ),
]
NonBlankText = Annotated[
    str,
    StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=500),
]
HttpUrlText = Annotated[
    str,
    StringConstraints(
        strict=True,
        max_length=2048,
        pattern=r"^https?://[^\s]+$",
    ),
]


def _parse_json_datetime(value: Any, info: ValidationInfo) -> Any:
    if info.mode == "json" and type(value) is str:
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return value
    return value


def _validate_kst_datetime(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamps must be timezone-aware and use KST (+09:00)")
    if value.utcoffset() != timedelta(hours=9):
        raise ValueError("timestamp must use KST offset +09:00")
    return value


KstDateTime = Annotated[
    datetime,
    BeforeValidator(_parse_json_datetime),
    AfterValidator(_validate_kst_datetime),
]


JSON_MAX_DEPTH = 64
JSON_MAX_NODES = 10_000
JSON_MAX_KEY_LENGTH = 512
JSON_MAX_STRING_LENGTH = 1_000_000
# Per-field limits contain local payloads; this cap prevents multi-field amplification.
ARTIFACT_MAX_JSON_NODES = 16_000

MAX_SOURCE_SNAPSHOTS = 64
MAX_INNING_SCORES = 30
MAX_STARTER_LINES = 2
MAX_RELIEVER_LINES = 64
MAX_TEAM_LINES = 2
MAX_TEAM_METRICS = 2
MAX_SEGMENT_PREDICTIONS = 2
MAX_DATA_QUALITY_FLAGS = 128
MAX_COMPONENT_SCORES = 6
MAX_MARKET_RESULTS = 64
MAX_SECONDARY_TAGS = 64
MAX_EXCLUSION_REASONS = 32
MAX_SOURCE_HASHES = 256


class FrozenJsonMapping(Mapping[str, Any]):
    """Tuple-backed immutable JSON mapping with safe deep-copy semantics."""

    __slots__ = ("_items", "_index")

    def __init__(self, items: tuple[tuple[str, Any], ...]) -> None:
        object.__setattr__(self, "_items", items)
        object.__setattr__(self, "_index", MappingProxyType(dict(items)))

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("FrozenJsonMapping is immutable")

    def __getitem__(self, key: str) -> Any:
        return self._index[key]

    def __iter__(self):
        return (key for key, _ in self._items)

    def __len__(self) -> int:
        return len(self._items)

    def items(self):
        return self._items

    def keys(self):
        return tuple(key for key, _ in self._items)

    def values(self):
        return tuple(value for _, value in self._items)

    def __deepcopy__(self, memo: dict[int, Any]) -> Self:
        memo[id(self)] = self
        return self

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Mapping):
            return NotImplemented
        return len(self) == len(other) and all(
            key in other and other[key] == value for key, value in self._items
        )

    def __repr__(self) -> str:
        return f"FrozenJsonMapping({dict(self._items)!r})"


def _freeze_json(
    value: Any,
    path: str = "$",
    *,
    depth: int = 0,
    node_count: list[int] | None = None,
) -> Any:
    if depth > JSON_MAX_DEPTH:
        raise ValueError(f"JSON depth exceeds maximum of {JSON_MAX_DEPTH}")
    if node_count is None:
        node_count = [0]
    node_count[0] += 1
    if node_count[0] > JSON_MAX_NODES:
        raise ValueError(f"JSON node count exceeds maximum of {JSON_MAX_NODES}")

    if isinstance(value, Mapping):
        frozen = []
        detect_duplicate_items = type(value) is not dict and not isinstance(
            value, FrozenJsonMapping
        )
        exact_keys = set() if detect_duplicate_items else None
        normalized_keys = set() if detect_duplicate_items else None
        for key, item in value.items():
            if type(key) is not str:
                raise ValueError(f"JSON object key at {path} must be a string")
            if len(key) > JSON_MAX_KEY_LENGTH:
                raise ValueError(
                    f"JSON key length at {path} exceeds maximum of "
                    f"{JSON_MAX_KEY_LENGTH}"
                )
            if detect_duplicate_items:
                normalized_key = "".join(
                    character
                    for character in key.casefold()
                    if character.isalnum()
                )
                assert exact_keys is not None
                assert normalized_keys is not None
                if key in exact_keys:
                    raise ValueError(
                        f"duplicate exact JSON object key at {path}: {key}"
                    )
                if normalized_key in normalized_keys:
                    raise ValueError(
                        f"duplicate normalized JSON object key at {path}: {key}"
                    )
                exact_keys.add(key)
                normalized_keys.add(normalized_key)
            frozen.append(
                (
                    key,
                    _freeze_json(
                        item,
                        f"{path}.{key}",
                        depth=depth + 1,
                        node_count=node_count,
                    ),
                )
            )
        return FrozenJsonMapping(tuple(frozen))
    if isinstance(value, (list, tuple)):
        return tuple(
            _freeze_json(
                item,
                f"{path}[{index}]",
                depth=depth + 1,
                node_count=node_count,
            )
            for index, item in enumerate(value)
        )
    if type(value) is str:
        if len(value) > JSON_MAX_STRING_LENGTH:
            raise ValueError(
                f"JSON string length at {path} exceeds maximum of "
                f"{JSON_MAX_STRING_LENGTH}"
            )
        return value
    if value is None or type(value) in (bool, int):
        return value
    if type(value) is float and isfinite(value):
        return value
    raise ValueError(f"value at {path} must be JSON-compatible")


def _freeze_json_object(value: dict[str, Any]) -> Mapping[str, Any]:
    try:
        return _freeze_json(value)
    except RecursionError:
        raise ValueError(
            f"JSON depth exceeds maximum of {JSON_MAX_DEPTH}"
        ) from None


def _thaw_json(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _thaw_json(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thaw_json(item) for item in value]
    return value


def _json_node_count(value: Any) -> int:
    if isinstance(value, Mapping):
        return 1 + sum(_json_node_count(item) for item in value.values())
    if isinstance(value, tuple):
        return 1 + sum(_json_node_count(item) for item in value)
    return 1


def _validate_combined_json_budget(
    artifact_name: str,
    values: tuple[Any, ...],
) -> None:
    total = sum(_json_node_count(value) for value in values)
    if total > ARTIFACT_MAX_JSON_NODES:
        raise ValueError(
            f"{artifact_name} combined JSON node budget exceeds "
            f"{ARTIFACT_MAX_JSON_NODES}"
        )


FrozenJsonObject = Annotated[
    dict[str, Any],
    AfterValidator(_freeze_json_object),
    PlainSerializer(_thaw_json, return_type=dict),
]


def flatten_keys(value: Any, prefix: str = "") -> frozenset[str]:
    """Return lowercase key paths from nested JSON mappings and arrays."""

    keys = set()
    if isinstance(value, Mapping):
        for raw_key, item in value.items():
            key = str(raw_key).lower()
            path = f"{prefix}.{key}" if prefix else key
            keys.add(path)
            keys.update(flatten_keys(item, path))
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            path = f"{prefix}[{index}]"
            keys.update(flatten_keys(item, path))
    return frozenset(keys)


_CAMEL_BOUNDARY = re.compile(
    r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])"
)
_NON_ALNUM = re.compile(r"[^A-Za-z0-9]+")
_MARKET_PRODUCT_KEYS = frozenset(
    {
        ("full", "game", "total"),
        ("first", "five", "total"),
        ("full", "game", "handicap"),
        ("first", "five", "handicap"),
        ("run", "line"),
        ("total", "line"),
    }
)
_MARKET_CONTEXT_TOKENS = frozenset(
    {
        "bet",
        "betting",
        "wager",
        "bookmaker",
        "sportsbook",
        "market",
        "moneyline",
        "betman",
        "oddsportal",
        "vig",
        "juice",
    }
)
_UNAMBIGUOUS_MARKET_CONTEXT_PREFIXES = (
    "betting",
    "betman",
    "wager",
    "bookmaker",
    "sportsbook",
    "market",
    "moneyline",
    "oddsportal",
)
_EXPLICIT_MARKET_COMPOUND_SUFFIXES = (
    "odds",
    "oddsratio",
    "oddsratios",
    "logodds",
    "line",
    "price",
    "spread",
    "total",
    "payout",
    "handicap",
    "movement",
    "threshold",
    "vig",
    "juice",
)
_AMBIGUOUS_MARKET_COMPOUNDS = (
    ("bet", _EXPLICIT_MARKET_COMPOUND_SUFFIXES),
    (
        "vig",
        _EXPLICIT_MARKET_COMPOUND_SUFFIXES
        + ("rate", "percent", "percentage"),
    ),
    (
        "juice",
        _EXPLICIT_MARKET_COMPOUND_SUFFIXES
        + ("rate", "percent", "percentage"),
    ),
)
_PROTECTED_MARKET_COMPACTS = (
    "explicitselections",
    "moneyline",
    "openingline",
    "closingline",
    "bettingline",
    "wagerline",
    "runline",
    "totalline",
    "overunder",
    "wagerprice",
    "marketprice",
    "moneylineprice",
    "decimalprice",
    "americanprice",
    "fractionalprice",
    "decimalodds",
    "americanodds",
    "fractionalodds",
    "impliedodds",
    "marketmovement",
    "linemovement",
    "oddsmovement",
    "pointspread",
    "openingtotal",
    "closingtotal",
    "fullgametotal",
    "firstfivetotal",
    "fullgamehandicap",
    "firstfivehandicap",
)
_MARKET_ACTIVITY_TOKENS = frozenset(
    {"wager", "betting", "bet", "vig", "juice"}
)
_PRICE_CONTEXT_TOKENS = frozenset(
    {"wager", "market", "moneyline", "decimal", "american", "fractional"}
)


def _normalized_key_tokens(key: str) -> tuple[str, ...]:
    separated = _CAMEL_BOUNDARY.sub("_", key)
    singular = {
        "movements": "movement",
        "markets": "market",
        "lines": "line",
        "sportsbooks": "sportsbook",
        "bookmakers": "bookmaker",
        "prices": "price",
        "ratios": "ratio",
        "thresholds": "threshold",
    }
    return tuple(
        singular.get(token, token)
        for token in (part.casefold() for part in _NON_ALNUM.split(separated))
        if token
    )


def _compact_key(key: str) -> str:
    return "".join(part.casefold() for part in _NON_ALNUM.split(key) if part)


def _is_allowed_statistical_odds(compact: str) -> bool:
    return compact.endswith(("logodds", "oddsratio", "oddsratios"))


def _has_market_context(key: str) -> bool:
    token_set = frozenset(_normalized_key_tokens(key))
    compact = _compact_key(key)
    if token_set & _MARKET_CONTEXT_TOKENS:
        return True
    if compact.startswith(_UNAMBIGUOUS_MARKET_CONTEXT_PREFIXES):
        return True
    return any(
        compact.startswith(prefix + suffix)
        for prefix, suffixes in _AMBIGUOUS_MARKET_COMPOUNDS
        for suffix in suffixes
    )


def _is_forbidden_market_path(
    key: str,
    ancestor_keys: tuple[str, ...],
) -> bool:
    compact = _compact_key(key)
    key_tokens = _normalized_key_tokens(key)
    token_set = frozenset(key_tokens)
    path_keys = (*ancestor_keys, key)

    if any(_has_market_context(path_key) for path_key in path_keys):
        return True
    if "payout" in key_tokens or "payout" in compact:
        return True
    if token_set & _MARKET_ACTIVITY_TOKENS:
        return True
    if any(protected in compact for protected in _PROTECTED_MARKET_COMPACTS):
        return True
    if key_tokens in _MARKET_PRODUCT_KEYS:
        return True
    if "handicap" in key_tokens or "handicap" in compact:
        return True
    if "moneyline" in key_tokens:
        return True
    if "price" in key_tokens and token_set & _PRICE_CONTEXT_TOKENS:
        return True
    if _is_allowed_statistical_odds(compact):
        return False
    if "odds" in compact:
        return True

    ancestor_sets = tuple(
        frozenset(_normalized_key_tokens(ancestor)) for ancestor in ancestor_keys
    )
    if key_tokens == ("price",) and any(
        tokens & _PRICE_CONTEXT_TOKENS
        for tokens in ancestor_sets
    ):
        return True
    if key_tokens == ("movement",) and any(
        tokens & {"line", "odds", "market"}
        for tokens in ancestor_sets
    ):
        return True
    return False


def _extended_market_keys(
    value: Any,
    prefix: str = "",
    ancestor_keys: tuple[str, ...] = (),
) -> frozenset[str]:
    forbidden = set()
    if isinstance(value, Mapping):
        for raw_key, item in value.items():
            key = str(raw_key)
            path = f"{prefix}.{key}" if prefix else key
            if _is_forbidden_market_path(key, ancestor_keys):
                forbidden.add(path)
            forbidden.update(
                _extended_market_keys(
                    item,
                    path,
                    (*ancestor_keys, key),
                )
            )
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            path = f"{prefix}[{index}]"
            forbidden.update(_extended_market_keys(item, path, ancestor_keys))
    return frozenset(forbidden)


class Phase(str, Enum):
    PRELINEUP = "PRELINEUP"
    FINAL = "FINAL"


class Segment(str, Enum):
    FULL_GAME = "FULL_GAME"
    FIRST_FIVE = "FIRST_FIVE"


class DataQualitySeverity(str, Enum):
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"


class OfficialStatus(str, Enum):
    FINAL = "FINAL"
    SUSPENDED = "SUSPENDED"
    POSTPONED = "POSTPONED"
    CANCELLED = "CANCELLED"
    NO_CONTEST = "NO_CONTEST"


class ScriptGrade(str, Enum):
    A = "A"
    B = "B"
    C = "C"
    EXCLUDED = "EXCLUDED"


class ComponentName(str, Enum):
    STARTER_SURVIVAL = "STARTER_SURVIVAL"
    SCORING_ENVIRONMENT = "SCORING_ENVIRONMENT"
    SIDE_MARGIN = "SIDE_MARGIN"
    TRAFFIC_CREATION = "TRAFFIC_CREATION"
    RUN_CONVERSION = "RUN_CONVERSION"
    BULLPEN_TIMING_EFFECT = "BULLPEN_TIMING_EFFECT"


class PrimaryCause(str, Enum):
    STARTER = "starter"
    OFFENSE = "offense"
    BULLPEN_DEFENSE = "bullpen_defense"
    SEGMENT_TRANSLATION = "segment_translation"
    DATA_UNCERTAINTY = "data_uncertainty"
    EXTERNAL_VARIANCE = "external_variance"


def _enum_parser(enum_type: type[Enum]):
    def parse(value: Any) -> Enum:
        if isinstance(value, enum_type):
            return value
        if type(value) is str:
            try:
                return enum_type(value)
            except ValueError:
                pass
        raise ValueError(
            f"value must be an exact string or {enum_type.__name__} instance"
        )

    return parse


def _require_ordered_collection(value: Any) -> Any:
    if not isinstance(value, (list, tuple)):
        raise ValueError("tuple fields require an ordered collection")
    return value


PhaseValue = Annotated[Phase, BeforeValidator(_enum_parser(Phase))]
SegmentValue = Annotated[Segment, BeforeValidator(_enum_parser(Segment))]
SeverityValue = Annotated[
    DataQualitySeverity,
    BeforeValidator(_enum_parser(DataQualitySeverity)),
]
OfficialStatusValue = Annotated[
    OfficialStatus,
    BeforeValidator(_enum_parser(OfficialStatus)),
]
ScriptGradeValue = Annotated[
    ScriptGrade,
    BeforeValidator(_enum_parser(ScriptGrade)),
]
ComponentNameValue = Annotated[
    ComponentName,
    BeforeValidator(_enum_parser(ComponentName)),
]
PrimaryCauseValue = Annotated[
    PrimaryCause,
    BeforeValidator(_enum_parser(PrimaryCause)),
]


class TeamIdentity(StrictArtifactModel):
    team_id: StableId
    name: NonBlankText | None = None


class StarterIdentity(StrictArtifactModel):
    player_id: StableId
    team_id: StableId
    name: NonBlankText | None = None


class SourceSnapshot(StrictArtifactModel):
    source_name: StableId
    source_url: HttpUrlText | None = None
    sha256: Sha256 | None = None
    captured_at: KstDateTime | None = None


class MarketThresholds(StrictArtifactModel):
    full_game_handicap: float | None = None
    full_game_handicap_team_id: StableId | None = None
    full_game_total: float | None = Field(default=None, ge=0)
    first_five_handicap: float | None = None
    first_five_total: float | None = Field(default=None, ge=0)
    source_name: StableId | None = None
    source_url: HttpUrlText | None = None
    source_hash: Sha256 | None = None


class MarketSelection(StrictArtifactModel):
    kind: Literal["winner", "full_total", "first_five_total", "handicap"]
    value: float | None = None
    direction: Literal["over", "under"] | None = None
    team_id: StableId | None = None

    @model_validator(mode="after")
    def validate_selection_shape(self):
        if self.kind in ("full_total", "first_five_total"):
            if (
                self.value is None
                or self.direction is None
                or self.team_id is not None
            ):
                raise ValueError("total selection requires direction and no team ID")
        elif self.kind == "handicap":
            if self.value is None or self.team_id is None or self.direction is not None:
                raise ValueError(
                    "handicap selection requires a value, team ID, and no direction"
                )
        elif (
            self.value is not None
            or self.team_id is None
            or self.direction is not None
        ):
            raise ValueError(
                "winner selection requires a team ID and no numeric threshold"
            )
        return self


class PredictionInterval(StrictArtifactModel):
    lower: float
    median: float
    upper: float
    coverage: float = Field(gt=0, lt=1)

    @model_validator(mode="after")
    def validate_order(self):
        if not self.lower <= self.median <= self.upper:
            raise ValueError(
                "prediction interval must satisfy lower <= median <= upper"
            )
        return self


class PredictionIntervals(StrictArtifactModel):
    home_runs: PredictionInterval
    away_runs: PredictionInterval
    total_runs: PredictionInterval


class SegmentPrediction(StrictArtifactModel):
    segment: SegmentValue
    expected_home_runs: float = Field(ge=0)
    expected_away_runs: float = Field(ge=0)
    home_win_probability: float = Field(ge=0, le=1)


class DataQualityFlag(StrictArtifactModel):
    code: StableId
    severity: SeverityValue
    message: NonBlankText
    evidence: FrozenJsonObject


class PregameArtifact(StrictArtifactModel):
    schema_version: Literal["2.0"]
    model_version: StableId
    game_id: StableId
    scheduled_first_pitch: KstDateTime
    generated_at: KstDateTime
    phase: PhaseValue
    immutable: Literal[True]
    home_team: TeamIdentity
    away_team: TeamIdentity
    home_starter: StarterIdentity
    away_starter: StarterIdentity
    lineups: FrozenJsonObject
    bullpen: FrozenJsonObject
    park_weather: FrozenJsonObject
    market_thresholds: MarketThresholds | None = None
    market_selections: Annotated[
        tuple[MarketSelection, ...],
        BeforeValidator(_require_ordered_collection),
        Field(strict=False, max_length=MAX_MARKET_RESULTS),
    ] = ()
    source_snapshots: Annotated[
        tuple[SourceSnapshot, ...],
        BeforeValidator(_require_ordered_collection),
        Field(strict=False, max_length=MAX_SOURCE_SNAPSHOTS),
    ]
    features: FrozenJsonObject
    prediction_intervals: PredictionIntervals
    segment_predictions: Annotated[
        tuple[SegmentPrediction, ...],
        BeforeValidator(_require_ordered_collection),
        Field(
            strict=False,
            min_length=1,
            max_length=MAX_SEGMENT_PREDICTIONS,
        ),
    ]
    data_quality_flags: Annotated[
        tuple[DataQualityFlag, ...],
        BeforeValidator(_require_ordered_collection),
        Field(strict=False, max_length=MAX_DATA_QUALITY_FLAGS),
    ]
    baseball_input_hash: Sha256

    @model_validator(mode="after")
    def validate_pregame_boundary(self):
        if self.generated_at.tzinfo is None or self.scheduled_first_pitch.tzinfo is None:
            raise ValueError("timestamps must be timezone-aware")
        if self.phase == Phase.FINAL and self.generated_at >= self.scheduled_first_pitch:
            raise ValueError("final pregame artifact must precede first pitch")
        return self

    @model_validator(mode="after")
    def validate_pregame_evidence(self):
        if self.home_team.team_id == self.away_team.team_id:
            raise ValueError("home and away team IDs must differ")
        if self.home_starter.player_id == self.away_starter.player_id:
            raise ValueError("home and away starter player IDs must differ")
        if self.home_starter.team_id != self.home_team.team_id:
            raise ValueError("home starter team ID must match home team")
        if self.away_starter.team_id != self.away_team.team_id:
            raise ValueError("away starter team ID must match away team")
        extended_forbidden = _extended_market_keys(self.features)
        if extended_forbidden:
            raise ValueError(
                "market prices found in baseball features: "
                f"{sorted(extended_forbidden)}"
            )
        team_ids = {self.home_team.team_id, self.away_team.team_id, "HOME", "AWAY"}
        threshold_team = (
            self.market_thresholds.full_game_handicap_team_id
            if self.market_thresholds is not None
            else None
        )
        if threshold_team is not None and threshold_team not in team_ids:
            raise ValueError("market threshold team ID must identify a game team")
        if any(
            selection.team_id is not None and selection.team_id not in team_ids
            for selection in self.market_selections
        ):
            raise ValueError("market selection team ID must identify a game team")
        _validate_combined_json_budget(
            "PregameArtifact",
            (
                self.lineups,
                self.bullpen,
                self.park_weather,
                self.features,
                *(flag.evidence for flag in self.data_quality_flags),
            ),
        )
        segments = [prediction.segment for prediction in self.segment_predictions]
        if len(segments) != 2 or set(segments) != {
            Segment.FIRST_FIVE,
            Segment.FULL_GAME,
        }:
            raise ValueError(
                "segment predictions require exactly one FIRST_FIVE and one FULL_GAME"
            )
        snapshot_revisions = [
            snapshot.sha256
            for snapshot in self.source_snapshots
            if snapshot.sha256 is not None
        ]
        if len(snapshot_revisions) != len(set(snapshot_revisions)):
            raise ValueError("source snapshot revisions must be unique")
        if self.phase == Phase.FINAL:
            if not any(
                snapshot.sha256 is not None for snapshot in self.source_snapshots
            ):
                raise ValueError("FINAL pregame requires a hashed source snapshot")
            if any(
                snapshot.captured_at is None
                or snapshot.captured_at > self.generated_at
                for snapshot in self.source_snapshots
            ):
                raise ValueError(
                    "FINAL pregame source captured_at must be present and at or "
                    "before generated_at"
                )
        return self


class ScoreLine(StrictArtifactModel):
    home: int = Field(ge=0)
    away: int = Field(ge=0)


class InningScore(StrictArtifactModel):
    inning: int = Field(ge=1, le=30)
    home: int | None = Field(ge=0)
    away: int = Field(ge=0)


class StarterLine(StrictArtifactModel):
    player_id: StableId
    team_id: StableId
    outs: int = Field(ge=0)
    batters_faced: int = Field(ge=0)
    pitches: int = Field(ge=0)
    hits: int = Field(ge=0)
    doubles: int = Field(ge=0)
    triples: int = Field(ge=0)
    home_runs: int = Field(ge=0)
    walks: int = Field(ge=0)
    hit_by_pitch: int = Field(ge=0)
    strikeouts: int = Field(ge=0)
    runs: int = Field(ge=0)

    @model_validator(mode="after")
    def validate_pitching_counts(self):
        if self.outs > self.batters_faced:
            raise ValueError("starter outs cannot exceed batters faced")
        if self.batters_faced < self.hits + self.walks + self.hit_by_pitch:
            raise ValueError(
                "starter batters faced must cover hits, walks, and hit by pitch"
            )
        if self.strikeouts > self.batters_faced:
            raise ValueError("starter strikeouts cannot exceed batters faced")
        if self.home_runs > self.hits:
            raise ValueError("starter home runs cannot exceed hits")
        if self.doubles + self.triples + self.home_runs > self.hits:
            raise ValueError("starter extra-base hits cannot exceed hits")
        return self


class RelieverLine(StrictArtifactModel):
    player_id: StableId
    team_id: StableId
    role: StableId
    entry_inning: int = Field(ge=1, le=30)
    outs: int = Field(ge=0)
    pitches: int = Field(ge=0)
    inherited_runners: int = Field(ge=0)
    runs: int = Field(ge=0)


class TeamLine(StrictArtifactModel):
    team_id: StableId
    hits: int = Field(ge=0)
    walks: int = Field(ge=0)
    hit_by_pitch: int = Field(ge=0)
    extra_base_hits: int = Field(ge=0)
    home_runs: int = Field(ge=0)
    grounded_into_double_plays: int = Field(ge=0)
    left_on_base: int = Field(ge=0)
    stolen_bases: int = Field(ge=0)
    caught_stealing: int = Field(ge=0)
    errors: int = Field(ge=0)
    runs: int = Field(ge=0)

    @model_validator(mode="after")
    def validate_batting_counts(self):
        if self.home_runs > self.extra_base_hits:
            raise ValueError("team home runs cannot exceed extra-base hits")
        if self.extra_base_hits > self.hits:
            raise ValueError("team extra-base hits cannot exceed hits")
        return self


class TeamMetric(StrictArtifactModel):
    team_id: StableId
    value: float


class PostgameArtifact(StrictArtifactModel):
    schema_version: Literal["2.0"]
    model_version: StableId
    game_id: StableId
    home_team: TeamIdentity
    away_team: TeamIdentity
    official_status: OfficialStatusValue
    completed_at: KstDateTime | None = None
    final_score: ScoreLine | None = None
    first_five_score: ScoreLine | None = None
    inning_scores: Annotated[
        tuple[InningScore, ...],
        BeforeValidator(_require_ordered_collection),
        Field(strict=False, max_length=MAX_INNING_SCORES),
    ] = ()
    starter_lines: Annotated[
        tuple[StarterLine, ...],
        BeforeValidator(_require_ordered_collection),
        Field(strict=False, max_length=MAX_STARTER_LINES),
    ] = ()
    reliever_lines: Annotated[
        tuple[RelieverLine, ...],
        BeforeValidator(_require_ordered_collection),
        Field(strict=False, max_length=MAX_RELIEVER_LINES),
    ] = ()
    team_lines: Annotated[
        tuple[TeamLine, ...],
        BeforeValidator(_require_ordered_collection),
        Field(strict=False, max_length=MAX_TEAM_LINES),
    ] = ()
    base_runs: Annotated[
        tuple[TeamMetric, ...],
        BeforeValidator(_require_ordered_collection),
        Field(strict=False, max_length=MAX_TEAM_METRICS),
    ] = ()
    re24: Annotated[
        tuple[TeamMetric, ...],
        BeforeValidator(_require_ordered_collection),
        Field(strict=False, max_length=MAX_TEAM_METRICS),
    ] | None = None
    exclusion_reasons: Annotated[
        tuple[StableId, ...],
        BeforeValidator(_require_ordered_collection),
        Field(strict=False, max_length=MAX_EXCLUSION_REASONS),
    ]
    source_snapshots: Annotated[
        tuple[SourceSnapshot, ...],
        BeforeValidator(_require_ordered_collection),
        Field(strict=False, max_length=MAX_SOURCE_SNAPSHOTS),
    ]
    reference_stats_revision: Sha256

    @model_validator(mode="after")
    def validate_postgame_evidence(self):
        if self.home_team.team_id == self.away_team.team_id:
            raise ValueError("home and away team IDs must differ")
        if len(self.exclusion_reasons) != len(set(self.exclusion_reasons)):
            raise ValueError("duplicate exclusion reasons are not allowed")
        snapshot_revisions = [
            snapshot.sha256
            for snapshot in self.source_snapshots
            if snapshot.sha256 is not None
        ]
        if len(snapshot_revisions) != len(set(snapshot_revisions)):
            raise ValueError("source snapshot revisions must be unique")
        team_ids = {self.home_team.team_id, self.away_team.team_id}
        self._validate_re24_contract(team_ids)
        if self.official_status == OfficialStatus.FINAL:
            hard_reasons = tuple(
                reason
                for reason in self.exclusion_reasons
                if reason != "re24_incomplete"
            )
            if hard_reasons:
                self._validate_excluded_final_evidence()
                return self
            self._validate_final_presence()
            self._validate_represented_evidence(team_ids)
            self._validate_final_evidence(team_ids)
            if self.re24 is None and self.exclusion_reasons != ("re24_incomplete",):
                raise ValueError("missing RE24 requires re24_incomplete")
            if self.re24 is not None and self.exclusion_reasons:
                raise ValueError("complete FINAL postgame cannot contain exclusions")
        else:
            self._validate_nonfinal_evidence()
        return self

    def _validate_final_presence(self) -> None:
        if (
            self.completed_at is None
            or self.final_score is None
            or self.first_five_score is None
            or not self.inning_scores
            or not self.starter_lines
            or not self.team_lines
        ):
            raise ValueError("FINAL postgame requires complete scores and core lines")
        if not self.source_snapshots or any(
            snapshot.sha256 is None for snapshot in self.source_snapshots
        ):
            raise ValueError("FINAL postgame requires hashed source snapshots")

    def _validate_re24_contract(self, team_ids: set[str]) -> None:
        if self.re24 is None:
            return
        if not self.re24:
            raise ValueError("RE24 cannot be empty")
        if len(self.re24) != 2:
            raise ValueError("RE24 requires exactly two team metrics")
        metric_ids = {metric.team_id for metric in self.re24}
        if metric_ids != team_ids:
            raise ValueError("RE24 requires exactly one metric per team")
        if "re24_incomplete" in self.exclusion_reasons:
            raise ValueError("RE24 completeness reason must match present RE24")

    def _validate_represented_evidence(self, team_ids: set[str]) -> None:
        all_lines = (*self.starter_lines, *self.reliever_lines, *self.team_lines)
        if any(line.team_id not in team_ids for line in all_lines):
            raise ValueError("postgame line contains a team ID outside this game")
        self._validate_pitcher_identities()
        team_line_ids = [line.team_id for line in self.team_lines]
        if len(team_line_ids) != len(set(team_line_ids)):
            raise ValueError("team-line team IDs must be unique")
        self._validate_metric_teams(team_ids)

        inning_numbers = [line.inning for line in self.inning_scores]
        if len(inning_numbers) != len(set(inning_numbers)):
            raise ValueError("inning scores must have unique inning numbers")
        if inning_numbers and set(inning_numbers) != set(
            range(1, max(inning_numbers) + 1)
        ):
            raise ValueError("inning scores must be contiguous starting at one")
        if self.first_five_score is not None:
            if not set(range(1, 6)).issubset(inning_numbers):
                raise ValueError(
                    "first-five score requires innings one through five"
                )
            first_five = [line for line in self.inning_scores if line.inning <= 5]
            if any(line.home is None for line in first_five):
                raise ValueError(
                    "first-five score requires complete inning runs"
                )
            first_five_runs = (
                sum(line.home for line in first_five if line.home is not None),
                sum(line.away for line in first_five),
            )
            if first_five_runs != (
                self.first_five_score.home,
                self.first_five_score.away,
            ):
                raise ValueError("inning scores must equal the first-five score")

    def _validate_pitcher_identities(self) -> None:
        starter_ids = [line.player_id for line in self.starter_lines]
        if len(starter_ids) != len(set(starter_ids)):
            raise ValueError("starter player IDs must differ")

        pitcher_teams: dict[str, str] = {}
        for line in (*self.starter_lines, *self.reliever_lines):
            existing_team = pitcher_teams.get(line.player_id)
            if existing_team is not None and existing_team != line.team_id:
                raise ValueError("pitcher identity cannot appear for both teams")
            pitcher_teams[line.player_id] = line.team_id

        reliever_ids = [line.player_id for line in self.reliever_lines]
        if len(reliever_ids) != len(set(reliever_ids)):
            raise ValueError("duplicate reliever player IDs are not allowed")
        if set(starter_ids) & set(reliever_ids):
            raise ValueError("pitcher cannot appear as both starter and reliever")

    def _validate_final_evidence(self, team_ids: set[str]) -> None:
        if self.exclusion_reasons not in ((), ("re24_incomplete",)):
            raise ValueError("FINAL postgame contains an unsupported quality reason")

        if len(self.starter_lines) != 2 or {
            line.team_id for line in self.starter_lines
        } != team_ids:
            raise ValueError("FINAL postgame requires one starter line per team")
        if len(self.team_lines) != 2 or {
            line.team_id for line in self.team_lines
        } != team_ids:
            raise ValueError("FINAL postgame requires one team line per team")
        self._validate_final_inning_completeness()
        self._validate_score_coherence()
        self._validate_pitcher_game_coherence()

    def _validate_final_inning_completeness(self) -> None:
        assert self.final_score is not None
        missing_home = [line for line in self.inning_scores if line.home is None]
        if not missing_home:
            return
        if len(missing_home) != 1:
            raise ValueError("FINAL inning evidence contains missing home runs")

        last_inning = max(line.inning for line in self.inning_scores)
        missing_line = missing_home[0]
        known_home_runs = sum(
            line.home for line in self.inning_scores if line.home is not None
        )
        away_runs = sum(line.away for line in self.inning_scores)
        legitimate_unplayed_half = (
            missing_line.inning == last_inning
            and last_inning >= 9
            and self.final_score.home > self.final_score.away
            and known_home_runs == self.final_score.home
            and away_runs == self.final_score.away
        )
        if not legitimate_unplayed_half:
            raise ValueError(
                "FINAL missing home runs are allowed only for an unplayed home half"
            )

    def _validate_nonfinal_evidence(self) -> None:
        if not self.source_snapshots or any(
            snapshot.sha256 is None for snapshot in self.source_snapshots
        ):
            raise ValueError("non-final postgame requires hashed source snapshots")
        if not self.exclusion_reasons:
            raise ValueError("non-final postgame requires exclusion reasons")
        completed_game_evidence = (
            self.completed_at is not None or self.final_score is not None
            or self.first_five_score is not None
            or bool(self.inning_scores)
            or bool(self.starter_lines)
            or bool(self.reliever_lines)
            or bool(self.team_lines)
            or bool(self.base_runs)
            or self.re24 is not None
        )
        if completed_game_evidence:
            raise ValueError(
                "non-final postgame cannot contain completed-game evidence"
            )

    def _validate_excluded_final_evidence(self) -> None:
        if not self.source_snapshots or any(
            snapshot.sha256 is None for snapshot in self.source_snapshots
        ):
            raise ValueError("excluded FINAL postgame requires hashed source snapshots")
        completed_game_evidence = (
            self.completed_at is not None
            or self.final_score is not None
            or self.first_five_score is not None
            or bool(self.inning_scores)
            or bool(self.starter_lines)
            or bool(self.reliever_lines)
            or bool(self.team_lines)
            or bool(self.base_runs)
            or self.re24 is not None
        )
        if completed_game_evidence:
            raise ValueError(
                "excluded FINAL postgame cannot contain partial completed-game evidence"
            )

    def _validate_pitcher_game_coherence(self) -> None:
        assert self.final_score is not None
        last_inning = max(line.inning for line in self.inning_scores)
        last_line = next(
            line for line in self.inning_scores if line.inning == last_inning
        )
        defensive_innings = {
            self.home_team.team_id: last_inning,
            self.away_team.team_id: (
                last_inning - 1 if last_line.home is None else last_inning
            ),
        }

        for starter in self.starter_lines:
            if starter.outs > defensive_innings[starter.team_id] * 3:
                raise ValueError(
                    "starter outs cannot exceed represented defensive outs"
                )
        for reliever in self.reliever_lines:
            if reliever.entry_inning > defensive_innings[reliever.team_id]:
                raise ValueError(
                    "reliever entry inning must fit represented defensive innings"
                )

        pitcher_outs = {team_id: 0 for team_id in defensive_innings}
        for pitcher in (*self.starter_lines, *self.reliever_lines):
            pitcher_outs[pitcher.team_id] += pitcher.outs
        if last_line.home is None:
            away_outs = ((last_inning - 1) * 3,) * 2
        elif last_inning >= 5 and self.final_score.home > self.final_score.away:
            away_outs = ((last_inning - 1) * 3, last_inning * 3 - 1)
        else:
            away_outs = (last_inning * 3,) * 2
        expected_outs = {
            self.home_team.team_id: (last_inning * 3, last_inning * 3),
            self.away_team.team_id: away_outs,
        }
        for team_id, outs in pitcher_outs.items():
            lower, upper = expected_outs[team_id]
            if not lower <= outs <= upper:
                raise ValueError(
                    "pitcher outs must match represented defensive outs"
                )
        for reliever in self.reliever_lines:
            outs_before_entry = (reliever.entry_inning - 1) * 3
            outs_remaining = pitcher_outs[reliever.team_id] - outs_before_entry
            if reliever.outs > max(outs_remaining, 0):
                raise ValueError(
                    "reliever outs cannot exceed outs remaining after entry"
                )
        for team_id in defensive_innings:
            team_relievers = tuple(
                line for line in self.reliever_lines if line.team_id == team_id
            )
            for entry_inning in {line.entry_inning for line in team_relievers}:
                cumulative_outs = sum(
                    line.outs
                    for line in team_relievers
                    if line.entry_inning >= entry_inning
                )
                outs_before_entry = (entry_inning - 1) * 3
                outs_remaining = pitcher_outs[team_id] - outs_before_entry
                if cumulative_outs > max(outs_remaining, 0):
                    raise ValueError(
                        "cumulative reliever outs cannot exceed outs remaining "
                        "after entry"
                    )
        starters = {line.team_id: line for line in self.starter_lines}
        for team_id in defensive_innings:
            completed_outs = starters[team_id].outs
            entry_innings = sorted(
                {
                    line.entry_inning
                    for line in self.reliever_lines
                    if line.team_id == team_id
                }
            )
            for entry_inning in entry_innings:
                earliest_outs = (entry_inning - 1) * 3
                latest_outs = entry_inning * 3 - 1
                if not earliest_outs <= completed_outs <= latest_outs:
                    raise ValueError(
                        "pitcher outs before reliever entry violate "
                        "chronological handoff windows"
                    )
                same_inning_outs = tuple(
                    line.outs
                    for line in self.reliever_lines
                    if line.team_id == team_id
                    and line.entry_inning == entry_inning
                )
                if len(same_inning_outs) > 1:
                    remaining_inning_outs = 3 - (completed_outs - earliest_outs)
                    outs_before_last_handoff = (
                        sum(same_inning_outs) - max(same_inning_outs)
                    )
                    if outs_before_last_handoff >= remaining_inning_outs:
                        raise ValueError(
                            "same-inning reliever outs cannot fit a feasible "
                            "chronological handoff"
                        )
                completed_outs += sum(same_inning_outs)

        charged_runs = {team_id: 0 for team_id in defensive_innings}
        for pitcher in (*self.starter_lines, *self.reliever_lines):
            charged_runs[pitcher.team_id] += pitcher.runs
        if charged_runs != {
            self.home_team.team_id: self.final_score.away,
            self.away_team.team_id: self.final_score.home,
        }:
            raise ValueError(
                "charged pitcher runs must equal the opponent final score"
            )

    def _validate_metric_teams(self, team_ids: set[str]) -> None:
        for field_name, metrics in (
            ("BaseRuns", self.base_runs),
            ("RE24", self.re24 or ()),
        ):
            metric_ids = [metric.team_id for metric in metrics]
            if len(metric_ids) != len(set(metric_ids)) or any(
                team_id not in team_ids for team_id in metric_ids
            ):
                raise ValueError(
                    f"{field_name} team identities must be unique and valid"
                )
            if field_name == "BaseRuns" and any(
                metric.value < 0 for metric in metrics
            ):
                raise ValueError("BaseRuns values must be nonnegative")

    def _validate_score_coherence(self) -> None:
        assert self.final_score is not None
        assert self.first_five_score is not None
        away_runs = sum(line.away for line in self.inning_scores)
        home_runs = sum(
            line.home for line in self.inning_scores if line.home is not None
        )
        if (home_runs, away_runs) != (self.final_score.home, self.final_score.away):
            raise ValueError("inning scores must equal the final score")

        team_runs = {line.team_id: line.runs for line in self.team_lines}
        if team_runs != {
            self.home_team.team_id: self.final_score.home,
            self.away_team.team_id: self.final_score.away,
        }:
            raise ValueError("team-line runs must equal the final score")


class ComponentScore(StrictArtifactModel):
    name: ComponentNameValue
    score: float | None = Field(default=None, ge=0, le=100)
    weight: int = Field(ge=0, le=100)
    scorable: bool
    evidence: FrozenJsonObject

    @model_validator(mode="after")
    def validate_scorable_evidence(self):
        if self.score not in (None, 0.0, 50.0, 100.0):
            raise ValueError("component score must be 0, 50, or 100")
        if self.scorable != (self.score is not None):
            raise ValueError("component scorable state must match score presence")
        if self.evidence.get("scorable") is not self.scorable:
            raise ValueError("component evidence must record its scorable state")
        if not self.scorable:
            reason = self.evidence.get("reason")
            if type(reason) is not str or not reason.strip():
                raise ValueError("unscorable component evidence requires a reason")
        return self


class MarketResult(StrictArtifactModel):
    market_id: StableId
    threshold: float | None = None
    result: StableId
    evidence: FrozenJsonObject


class AuditEvidence(StrictArtifactModel):
    scorable_component_count: int = Field(ge=0, le=MAX_COMPONENT_SCORES)
    scorable_original_weight: int = Field(ge=0, le=100)
    minimum_scorable_components: int = Field(ge=1, le=MAX_COMPONENT_SCORES)
    minimum_original_weight: int = Field(ge=0, le=100)
    sufficient_for_score: bool
    primary_source_supported: bool
    primary_source_inverted: bool
    starter_collapse_inverted: bool
    projected_survivor_inverted: bool = False
    timing_inverted: bool
    central_scenario_reversed: bool
    side_supported: bool
    scoring_environment_supported: bool
    score_meets_a_threshold: bool
    a_eligible: bool
    a_ineligibility_reasons: Annotated[
        tuple[StableId, ...],
        BeforeValidator(_require_ordered_collection),
        Field(strict=False, max_length=MAX_EXCLUSION_REASONS),
    ]

    @model_validator(mode="after")
    def validate_evidence_gate(self):
        expected_sufficient = (
            self.scorable_original_weight > 0
            and self.scorable_component_count >= self.minimum_scorable_components
            and self.scorable_original_weight >= self.minimum_original_weight
        )
        if self.sufficient_for_score != expected_sufficient:
            raise ValueError("audit evidence sufficiency does not match its counts")
        expected_a_eligible = (
            self.sufficient_for_score
            and self.score_meets_a_threshold
            and self.primary_source_supported
            and not self.primary_source_inverted
            and not self.starter_collapse_inverted
            and not self.projected_survivor_inverted
            and not self.timing_inverted
            and not self.central_scenario_reversed
        )
        if self.a_eligible != expected_a_eligible:
            raise ValueError("audit A eligibility does not match its evidence")
        if self.a_eligible == bool(self.a_ineligibility_reasons):
            raise ValueError(
                "A eligibility requires no reasons and ineligibility requires reasons"
            )
        if len(self.a_ineligibility_reasons) != len(
            set(self.a_ineligibility_reasons)
        ):
            raise ValueError("duplicate A ineligibility reasons are not allowed")
        return self


class AuditArtifact(StrictArtifactModel):
    schema_version: Literal["2.0"]
    game_id: StableId
    pregame_revision: Sha256
    postgame_revision: Sha256
    reference_stats_revision: Sha256
    component_scores: Annotated[
        tuple[ComponentScore, ...],
        BeforeValidator(_require_ordered_collection),
        Field(strict=False, max_length=MAX_COMPONENT_SCORES),
    ]
    script_score: float = Field(ge=0, le=100)
    script_grade: ScriptGradeValue
    primary_cause: PrimaryCauseValue | None
    secondary_tags: Annotated[
        tuple[StableId, ...],
        BeforeValidator(_require_ordered_collection),
        Field(strict=False, max_length=MAX_SECONDARY_TAGS),
    ]
    market_results: Annotated[
        tuple[MarketResult, ...],
        BeforeValidator(_require_ordered_collection),
        Field(strict=False, max_length=MAX_MARKET_RESULTS),
    ]
    evidence: AuditEvidence
    exclusion_reasons: Annotated[
        tuple[StableId, ...],
        BeforeValidator(_require_ordered_collection),
        Field(strict=False, max_length=MAX_EXCLUSION_REASONS),
    ]

    @model_validator(mode="after")
    def validate_audit_contract(self):
        component_names = [component.name for component in self.component_scores]
        if len(component_names) != len(set(component_names)):
            raise ValueError("duplicate component names are not allowed")
        if set(component_names) != set(ComponentName):
            raise ValueError("audit artifact requires all six rubric components")
        market_ids = [result.market_id for result in self.market_results]
        if len(market_ids) != len(set(market_ids)):
            raise ValueError("duplicate market IDs are not allowed")
        if len(self.secondary_tags) != len(set(self.secondary_tags)):
            raise ValueError("duplicate secondary tags are not allowed")
        if len(self.exclusion_reasons) != len(set(self.exclusion_reasons)):
            raise ValueError("duplicate exclusion reasons are not allowed")
        _validate_combined_json_budget(
            "AuditArtifact",
            (
                *(component.evidence for component in self.component_scores),
                *(result.evidence for result in self.market_results),
            ),
        )
        scorable = [component for component in self.component_scores if component.scorable]
        if self.evidence.scorable_component_count != len(scorable):
            raise ValueError("audit evidence component count does not match scores")
        if self.evidence.scorable_original_weight != sum(
            component.weight for component in scorable
        ):
            raise ValueError("audit evidence weight does not match component scores")
        if self.evidence.score_meets_a_threshold != (self.script_score >= 75):
            raise ValueError("audit evidence score threshold does not match script score")
        if (self.script_grade == ScriptGrade.A) != self.evidence.a_eligible:
            raise ValueError("script grade A must match audit evidence eligibility")
        if self.script_grade == ScriptGrade.EXCLUDED:
            if not self.exclusion_reasons:
                raise ValueError("EXCLUDED audit requires exclusion reasons")
            if self.primary_cause is not None or self.script_score != 0:
                raise ValueError(
                    "EXCLUDED audit requires no primary cause and script score "
                    "exactly 0"
                )
            return self

        if self.primary_cause is None or self.exclusion_reasons:
            raise ValueError(
                "non-excluded audit requires a primary cause and no exclusion reasons"
            )
        if not self.evidence.sufficient_for_score:
            raise ValueError("non-excluded audit requires sufficient component evidence")
        expected_score = round(
            sum(component.weight * component.score for component in scorable)
            / self.evidence.scorable_original_weight,
            2,
        )
        if self.script_score != expected_score:
            raise ValueError(
                "script score does not match renormalized weighted component scores"
            )
        central_failure = (
            self.evidence.central_scenario_reversed
            and not self.evidence.side_supported
            and not self.evidence.scoring_environment_supported
        )
        expected_grade = (
            ScriptGrade.C
            if self.script_score < 45 or central_failure
            else ScriptGrade.A
            if self.evidence.a_eligible
            else ScriptGrade.B
        )
        if self.script_grade != expected_grade:
            raise ValueError("script grade does not match score and evidence")
        return self


class FittedArtifact(StrictArtifactModel):
    schema_version: Literal["2.0"]
    model_version: StableId
    generated_at: KstDateTime
    fitted_at: KstDateTime
    training_started_at: KstDateTime
    training_ended_at: KstDateTime
    feature_schema_hash: Sha256
    parameter_hash: Sha256
    training_data_hash: Sha256
    source_hashes: Annotated[
        tuple[Sha256, ...],
        BeforeValidator(_require_ordered_collection),
        Field(strict=False, min_length=1, max_length=MAX_SOURCE_HASHES),
    ]
    reference_stats_revision: Sha256
    parameters: FrozenJsonObject
    metrics: FrozenJsonObject

    @model_validator(mode="after")
    def validate_fitted_contract(self):
        if self.training_started_at > self.training_ended_at:
            raise ValueError("training bounds must be chronologically ordered")
        if self.training_ended_at >= self.fitted_at:
            raise ValueError("training must precede fit time")
        if self.fitted_at > self.generated_at:
            raise ValueError("fit must not follow generation time")
        if len(self.source_hashes) != len(set(self.source_hashes)):
            raise ValueError("duplicate source hashes are not allowed")
        if self.training_data_hash in self.source_hashes:
            raise ValueError("training/source hashes must be distinct")
        parameter_forbidden = _extended_market_keys(self.parameters)
        if parameter_forbidden:
            raise ValueError(
                "market prices found in fitted baseball parameters: "
                f"{sorted(parameter_forbidden)}"
            )
        metric_forbidden = _extended_market_keys(self.metrics)
        if metric_forbidden:
            raise ValueError(
                "market prices found in fitted baseball metrics: "
                f"{sorted(metric_forbidden)}"
            )
        _validate_combined_json_budget(
            "FittedArtifact",
            (self.parameters, self.metrics),
        )
        return self


__all__ = [
    "AuditArtifact",
    "AuditEvidence",
    "ComponentName",
    "ComponentScore",
    "DataQualityFlag",
    "DataQualitySeverity",
    "FittedArtifact",
    "InningScore",
    "MarketResult",
    "MarketSelection",
    "MarketThresholds",
    "OfficialStatus",
    "Phase",
    "PostgameArtifact",
    "PredictionInterval",
    "PredictionIntervals",
    "PregameArtifact",
    "PrimaryCause",
    "RelieverLine",
    "ScoreLine",
    "ScriptGrade",
    "Segment",
    "SegmentPrediction",
    "SourceSnapshot",
    "StarterIdentity",
    "StarterLine",
    "TeamIdentity",
    "TeamLine",
    "TeamMetric",
    "flatten_keys",
]
