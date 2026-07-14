"""Strict immutable artifact contracts for the KBO V2 model."""

from collections.abc import Mapping
from datetime import datetime, timedelta
from enum import Enum
from math import isfinite
import re
from types import MappingProxyType
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    PlainSerializer,
    StringConstraints,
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


def _validate_kst_datetime(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamps must be timezone-aware and use KST (+09:00)")
    if value.utcoffset() != timedelta(hours=9):
        raise ValueError("timestamp must use KST offset +09:00")
    return value


KstDateTime = Annotated[datetime, AfterValidator(_validate_kst_datetime)]


def _freeze_json(value: Any, path: str = "$") -> Any:
    if isinstance(value, Mapping):
        frozen = {}
        for key, item in value.items():
            if type(key) is not str:
                raise ValueError(f"JSON object key at {path} must be a string")
            frozen[key] = _freeze_json(item, f"{path}.{key}")
        return MappingProxyType(frozen)
    if isinstance(value, (list, tuple)):
        return tuple(
            _freeze_json(item, f"{path}[{index}]")
            for index, item in enumerate(value)
        )
    if value is None or type(value) in (bool, int, str):
        return value
    if type(value) is float and isfinite(value):
        return value
    raise ValueError(f"value at {path} must be JSON-compatible")


def _freeze_json_object(value: dict[str, Any]) -> Mapping[str, Any]:
    return _freeze_json(value)


def _thaw_json(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _thaw_json(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thaw_json(item) for item in value]
    return value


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
_MARKET_PRODUCT_TOKEN_SETS = frozenset(
    {
        frozenset({"full", "game", "total"}),
        frozenset({"first", "five", "total"}),
        frozenset({"full", "game", "handicap"}),
        frozenset({"first", "five", "handicap"}),
        frozenset({"run", "line"}),
        frozenset({"total", "line"}),
    }
)


def _normalized_key_tokens(key: str) -> frozenset[str]:
    separated = _CAMEL_BOUNDARY.sub("_", key)
    compact = "".join(part.casefold() for part in _NON_ALNUM.split(key) if part)
    singular = {
        "movements": "movement",
        "markets": "market",
        "lines": "line",
        "prices": "price",
        "thresholds": "threshold",
    }
    tokens = {
        singular.get(token, token)
        for token in (part.casefold() for part in _NON_ALNUM.split(separated))
        if token
    }
    for compound in ("betman", "moneyline", "oddsportal"):
        if compound in compact:
            tokens.add(compound)
    return frozenset(tokens)


def _is_forbidden_market_path(
    key: str, path_tokens: frozenset[str]
) -> bool:
    compact = "".join(part.casefold() for part in _NON_ALNUM.split(key) if part)
    if "odds" in compact or "payout" in compact:
        return True

    key_tokens = _normalized_key_tokens(key)
    if key_tokens in _MARKET_PRODUCT_TOKEN_SETS:
        return True
    if "moneyline" in key_tokens:
        return True
    if "price" in path_tokens and path_tokens & {
        "decimal",
        "market",
        "moneyline",
    }:
        return True
    if "movement" in path_tokens and path_tokens & {"market", "line", "odds"}:
        return True
    if "threshold" in path_tokens and path_tokens & {
        "market",
        "betman",
        "oddsportal",
    }:
        return True

    compact_patterns = (
        "decimalprice",
        "marketprice",
        "moneylineprice",
        "marketmovement",
        "linemovement",
        "oddsmovement",
        "marketthreshold",
    )
    return any(pattern in compact for pattern in compact_patterns)


def _extended_market_keys(
    value: Any,
    prefix: str = "",
    path_tokens: frozenset[str] = frozenset(),
) -> frozenset[str]:
    forbidden = set()
    if isinstance(value, Mapping):
        for raw_key, item in value.items():
            key = str(raw_key)
            path = f"{prefix}.{key}" if prefix else key
            current_tokens = path_tokens | _normalized_key_tokens(key)
            if _is_forbidden_market_path(key, current_tokens):
                forbidden.add(path)
            forbidden.update(_extended_market_keys(item, path, current_tokens))
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            path = f"{prefix}[{index}]"
            forbidden.update(_extended_market_keys(item, path, path_tokens))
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
    STARTER_SURVIVAL = "STARTER_SURVIVAL"
    SCORING_ENVIRONMENT = "SCORING_ENVIRONMENT"
    SIDE_MARGIN = "SIDE_MARGIN"
    TRAFFIC_CREATION = "TRAFFIC_CREATION"
    RUN_CONVERSION = "RUN_CONVERSION"
    BULLPEN_TIMING_EFFECT = "BULLPEN_TIMING_EFFECT"
    MIXED = "MIXED"


PhaseValue = Annotated[Phase, Field(strict=False)]
SegmentValue = Annotated[Segment, Field(strict=False)]
SeverityValue = Annotated[DataQualitySeverity, Field(strict=False)]
OfficialStatusValue = Annotated[OfficialStatus, Field(strict=False)]
ScriptGradeValue = Annotated[ScriptGrade, Field(strict=False)]
ComponentNameValue = Annotated[ComponentName, Field(strict=False)]
PrimaryCauseValue = Annotated[PrimaryCause, Field(strict=False)]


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
    full_game_total: float | None = Field(default=None, ge=0)
    first_five_handicap: float | None = None
    first_five_total: float | None = Field(default=None, ge=0)
    source_name: StableId | None = None
    source_url: HttpUrlText | None = None
    source_hash: Sha256 | None = None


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
    source_snapshots: Annotated[
        tuple[SourceSnapshot, ...], Field(strict=False)
    ]
    features: FrozenJsonObject
    prediction_intervals: PredictionIntervals
    segment_predictions: Annotated[
        tuple[SegmentPrediction, ...], Field(strict=False, min_length=1)
    ]
    data_quality_flags: Annotated[
        tuple[DataQualityFlag, ...], Field(strict=False)
    ]
    baseball_input_hash: Sha256

    @model_validator(mode="after")
    def validate_pregame_boundary(self):
        if self.generated_at.tzinfo is None or self.scheduled_first_pitch.tzinfo is None:
            raise ValueError("timestamps must be timezone-aware")
        if self.phase == Phase.FINAL and self.generated_at >= self.scheduled_first_pitch:
            raise ValueError("final pregame artifact must precede first pitch")
        forbidden = {key for key in flatten_keys(self.features) if "odds" in key or "payout" in key}
        if forbidden:
            raise ValueError(f"market prices found in baseball features: {sorted(forbidden)}")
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
        if self.phase == Phase.FINAL and not any(
            snapshot.sha256 is not None for snapshot in self.source_snapshots
        ):
            raise ValueError("FINAL pregame requires a hashed source snapshot")
        extended_forbidden = _extended_market_keys(self.features)
        if extended_forbidden:
            raise ValueError(
                "market prices or movement found in baseball features: "
                f"{sorted(extended_forbidden)}"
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


class RelieverLine(StrictArtifactModel):
    player_id: StableId
    team_id: StableId
    role: StableId
    entry_inning: int = Field(ge=1, le=30)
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
    inning_scores: Annotated[tuple[InningScore, ...], Field(strict=False)] = ()
    starter_lines: Annotated[tuple[StarterLine, ...], Field(strict=False)] = ()
    reliever_lines: Annotated[tuple[RelieverLine, ...], Field(strict=False)] = ()
    team_lines: Annotated[tuple[TeamLine, ...], Field(strict=False)] = ()
    base_runs: Annotated[tuple[TeamMetric, ...], Field(strict=False)] = ()
    re24: Annotated[tuple[TeamMetric, ...], Field(strict=False)] = ()
    exclusion_reasons: Annotated[tuple[StableId, ...], Field(strict=False)]
    source_snapshots: Annotated[
        tuple[SourceSnapshot, ...], Field(strict=False)
    ]
    reference_stats_revision: Sha256

    @model_validator(mode="after")
    def validate_postgame_evidence(self):
        if self.home_team.team_id == self.away_team.team_id:
            raise ValueError("home and away team IDs must differ")
        team_ids = {self.home_team.team_id, self.away_team.team_id}
        if self.official_status == OfficialStatus.FINAL:
            self._validate_final_presence()
            self._validate_represented_evidence(team_ids)
            self._validate_final_evidence(team_ids)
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
        if self.exclusion_reasons:
            raise ValueError("FINAL postgame must not contain exclusion reasons")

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
            or bool(self.re24)
        )
        if completed_game_evidence:
            raise ValueError(
                "non-final postgame cannot contain completed-game evidence"
            )

    def _validate_metric_teams(self, team_ids: set[str]) -> None:
        for field_name, metrics in (("BaseRuns", self.base_runs), ("RE24", self.re24)):
            metric_ids = [metric.team_id for metric in metrics]
            if len(metric_ids) != len(set(metric_ids)) or any(
                team_id not in team_ids for team_id in metric_ids
            ):
                raise ValueError(
                    f"{field_name} team identities must be unique and valid"
                )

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
    score: float = Field(ge=0, le=100)
    weight: int = Field(ge=0, le=100)
    evidence: FrozenJsonObject


class MarketResult(StrictArtifactModel):
    market_id: StableId
    threshold: float
    result: StableId
    evidence: FrozenJsonObject


class AuditArtifact(StrictArtifactModel):
    schema_version: Literal["2.0"]
    game_id: StableId
    pregame_revision: Sha256
    postgame_revision: Sha256
    reference_stats_revision: Sha256
    component_scores: Annotated[
        tuple[ComponentScore, ...], Field(strict=False)
    ]
    script_score: float = Field(ge=0, le=100)
    script_grade: ScriptGradeValue
    primary_cause: PrimaryCauseValue | None
    secondary_tags: Annotated[tuple[StableId, ...], Field(strict=False)]
    market_results: Annotated[tuple[MarketResult, ...], Field(strict=False)]
    exclusion_reasons: Annotated[tuple[StableId, ...], Field(strict=False)]

    @model_validator(mode="after")
    def validate_audit_contract(self):
        component_names = [component.name for component in self.component_scores]
        if len(component_names) != len(set(component_names)):
            raise ValueError("duplicate component names are not allowed")
        if self.script_grade == ScriptGrade.EXCLUDED:
            if not self.exclusion_reasons:
                raise ValueError("EXCLUDED audit requires exclusion reasons")
        elif self.primary_cause is None or self.exclusion_reasons:
            raise ValueError(
                "non-excluded audit requires a primary cause and no exclusion reasons"
            )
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
        tuple[Sha256, ...], Field(strict=False, min_length=1)
    ]
    reference_stats_revision: Sha256
    parameters: FrozenJsonObject
    metrics: FrozenJsonObject

    @model_validator(mode="after")
    def validate_fitted_contract(self):
        if self.training_started_at > self.training_ended_at:
            raise ValueError("training bounds must be chronologically ordered")
        forbidden = _extended_market_keys(self.parameters)
        if forbidden:
            raise ValueError(
                "market prices found in fitted baseball parameters: "
                f"{sorted(forbidden)}"
            )
        return self


__all__ = [
    "AuditArtifact",
    "ComponentName",
    "ComponentScore",
    "DataQualityFlag",
    "DataQualitySeverity",
    "FittedArtifact",
    "InningScore",
    "MarketResult",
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
