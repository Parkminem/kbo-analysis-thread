"""Locked-manifest validation and idempotent audit backfill orchestration."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
from typing import Any

from analysis_tools.model_v2.audit import grade_game
from analysis_tools.model_v2.config import ModelConfig, load_config
from analysis_tools.model_v2.reference_stats import ReferenceStatistics, validate_reference_statistics
from analysis_tools.model_v2.schemas import (
    AuditArtifact,
    ComponentName,
    PostgameArtifact,
    PregameArtifact,
    ScriptGrade,
    SourceSnapshot,
)
from analysis_tools.model_v2.postgame import Task6PostgameSource, normalize_postgame
from analysis_tools.model_v2.snapshots import ArtifactStore
from analysis_tools.model_v2.sources import (
    SourceSnapshotCache,
    canonical_json_hash,
    normalize_record,
    normalize_relay,
    normalize_schedule,
)


EXPECTED_CANDIDATE_COUNT = 73
AUDIT_WINDOW_START = date(2026, 6, 19)
AUDIT_WINDOW_END = date(2026, 7, 9)
KST = timezone(timedelta(hours=9))
_MANIFEST_SCHEMA_VERSION = 1
_CANDIDATE_STATUSES = {"FINAL", "CANCELLED", "SUSPENDED", "POSTPONED", "NO_CONTEST"}


class BackfillError(ValueError):
    """A locked manifest or audit backfill cannot be accepted safely."""


@dataclass(frozen=True)
class ManifestGame:
    game_id: str
    game_date: date
    away_team_id: str
    home_team_id: str
    venue: str | None
    scheduled_first_pitch: datetime
    official_status: str
    source_snapshot_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "game_id": self.game_id,
            "game_date": self.game_date.isoformat(),
            "away_team_id": self.away_team_id,
            "home_team_id": self.home_team_id,
            "venue": self.venue,
            "scheduled_first_pitch": self.scheduled_first_pitch.isoformat(),
            "official_status": self.official_status,
            "source_snapshot_hash": self.source_snapshot_hash,
        }


@dataclass(frozen=True)
class GameBackfillSummary:
    game_id: str
    status: str
    script_grade: str | None
    script_score: float | None
    primary_cause: str | None
    secondary_tags: tuple[str, ...]
    exclusion_reasons: tuple[str, ...]
    pregame_revision: str
    postgame_revision: str
    audit_revision: str
    artifact_paths: Mapping[str, str]

    @property
    def excluded(self) -> bool:
        return self.status == "EXCLUDED"

    def to_dict(self) -> dict[str, Any]:
        return {
            "game_id": self.game_id,
            "status": self.status,
            "script_grade": self.script_grade,
            "script_score": self.script_score,
            "primary_cause": self.primary_cause,
            "secondary_tags": list(self.secondary_tags),
            "exclusion_reasons": list(self.exclusion_reasons),
            "pregame_revision": self.pregame_revision,
            "postgame_revision": self.postgame_revision,
            "audit_revision": self.audit_revision,
            "artifact_paths": dict(self.artifact_paths),
        }


@dataclass(frozen=True)
class BackfillSummary:
    candidate_games: int
    scored_games: int
    excluded_games: int
    grade_counts: Mapping[str, int]
    unscorable_components: Mapping[str, int]
    games: tuple[GameBackfillSummary, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "candidate_games": self.candidate_games,
            "scored_games": self.scored_games,
            "excluded_games": self.excluded_games,
            "grade_counts": dict(self.grade_counts),
            "unscorable_components": dict(self.unscorable_components),
            "games": [game.to_dict() for game in self.games],
        }


EvidenceLoader = Callable[
    [ManifestGame],
    tuple[PregameArtifact | None, PostgameArtifact | None, Sequence[str]],
]


def load_manifest(
    path: str | Path,
    *,
    expected_count: int = EXPECTED_CANDIDATE_COUNT,
    start: date | None = None,
    end: date | None = None,
) -> tuple[ManifestGame, ...]:
    """Load and strictly validate the schedule-only candidate manifest."""

    path = Path(path)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise BackfillError(f"cannot read manifest: {path}") from error
    if type(raw) is not dict or raw.get("schema_version") != _MANIFEST_SCHEMA_VERSION:
        raise BackfillError("manifest schema_version must be 1")
    rows = raw.get("games")
    if type(rows) is not list:
        raise BackfillError("manifest games must be a list")
    window = raw.get("audit_window")
    if type(window) is dict and start is None and end is None and expected_count != EXPECTED_CANDIDATE_COUNT:
        try:
            start = date.fromisoformat(window["start"])
            end = date.fromisoformat(window["end"])
        except (KeyError, TypeError, ValueError) as error:
            raise BackfillError("manifest audit_window must contain ISO dates") from error
    start = AUDIT_WINDOW_START if start is None else start
    end = AUDIT_WINDOW_END if end is None else end
    if type(window) is not dict or window != {"start": start.isoformat(), "end": end.isoformat()}:
        raise BackfillError("manifest audit_window does not match the locked window")
    result: list[ManifestGame] = []
    seen: set[str] = set()
    for index, row in enumerate(rows):
        if type(row) is not dict:
            raise BackfillError(f"manifest game {index} must be an object")
        required = {
            "game_id", "game_date", "away_team_id", "home_team_id", "venue",
            "scheduled_first_pitch", "official_status", "source_snapshot_hash",
        }
        if set(row) != required:
            raise BackfillError(f"manifest game {index} fields are not schedule-only")
        try:
            game = ManifestGame(
                game_id=_text(row["game_id"], "game_id"),
                game_date=date.fromisoformat(_text(row["game_date"], "game_date")),
                away_team_id=_text(row["away_team_id"], "away_team_id"),
                home_team_id=_text(row["home_team_id"], "home_team_id"),
                venue=None if row["venue"] is None else _text(row["venue"], "venue"),
                scheduled_first_pitch=_parse_kst(row["scheduled_first_pitch"]),
                official_status=_text(row["official_status"], "official_status"),
                source_snapshot_hash=_hash(row["source_snapshot_hash"], "source_snapshot_hash"),
            )
        except (TypeError, ValueError) as error:
            raise BackfillError(f"invalid manifest game {index}: {error}") from error
        if game.game_id in seen:
            raise BackfillError(f"manifest game IDs must be unique: {game.game_id}")
        if not start <= game.game_date <= end:
            raise BackfillError(
                f"manifest game {game.game_id} is outside audit window {start}..{end}"
            )
        if game.away_team_id == game.home_team_id:
            raise BackfillError(f"manifest game has identical teams: {game.game_id}")
        if game.official_status not in _CANDIDATE_STATUSES:
            raise BackfillError(f"manifest game has unsupported official status: {game.game_id}")
        seen.add(game.game_id)
        result.append(game)
    if len(result) != expected_count:
        raise BackfillError(
            f"manifest must contain exactly {expected_count} candidate games; found {len(result)}"
        )
    return tuple(result)


def build_manifest(
    source_cache: str | Path,
    *,
    start: date,
    end: date,
    expected_count: int = EXPECTED_CANDIDATE_COUNT,
    output: str | Path,
) -> tuple[ManifestGame, ...]:
    """Build a locked manifest from cached daily schedule snapshots."""

    if start > end:
        raise BackfillError("manifest start must not be after end")
    cache = SourceSnapshotCache(source_cache)
    games: dict[str, ManifestGame] = {}
    for day in _dates(start, end):
        if not cache.exists("naver", day, "_daily", "schedule"):
            raise BackfillError(f"schedule cache missing for {day.isoformat()}")
        envelope = cache.read("naver", day, "_daily", "schedule")
        for game in normalize_schedule(envelope.payload):
            if game.official_status.upper() not in _CANDIDATE_STATUSES:
                continue
            if game.game_id in games:
                raise BackfillError(f"duplicate game identity in schedule cache: {game.game_id}")
            games[game.game_id] = ManifestGame(
                game_id=game.game_id,
                game_date=game.game_date,
                away_team_id=game.away_team_id,
                home_team_id=game.home_team_id,
                venue=game.venue,
                scheduled_first_pitch=game.first_pitch,
                official_status=game.official_status.upper(),
                source_snapshot_hash=envelope.payload_hash,
            )
    ordered = tuple(sorted(games.values(), key=lambda game: (game.game_date, game.scheduled_first_pitch, game.game_id)))
    if len(ordered) != expected_count:
        raise BackfillError(
            f"source cache produced {len(ordered)} candidate games; expected {expected_count}"
        )
    payload = {
        "schema_version": _MANIFEST_SCHEMA_VERSION,
        "audit_window": {"start": start.isoformat(), "end": end.isoformat()},
        "games": [game.to_dict() for game in ordered],
    }
    target = Path(output)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return ordered


def backfill_audit(
    config: ModelConfig | str | Path,
    manifest: str | Path,
    *,
    source_inventory: str | Path | None,
    reference_stats: ReferenceStatistics | str | Path,
    artifact_root: str | Path,
    evidence_loader: EvidenceLoader | None = None,
    expected_count: int | None = None,
    session: str | Path | None = None,
    source_cache: str | Path | None = None,
) -> BackfillSummary:
    """Backfill immutable artifacts without retaining raw session content."""

    config = load_config(Path(config)) if isinstance(config, (str, Path)) else config
    if type(config) is not ModelConfig:
        raise TypeError("config must be a ModelConfig or configuration path")
    reference_stats = (
        validate_reference_statistics(Path(reference_stats))
        if isinstance(reference_stats, (str, Path))
        else reference_stats
    )
    if type(reference_stats) is not ReferenceStatistics:
        raise TypeError("reference_stats must be ReferenceStatistics or an artifact path")
    candidates = load_manifest(
        manifest,
        expected_count=config.audit.expected_candidates if expected_count is None else expected_count,
    )
    inventory = _load_inventory(source_inventory)
    loader = evidence_loader or _inventory_loader(
        inventory,
        reference_stats,
        source_cache=source_cache,
        session=session,
    )
    store = ArtifactStore(artifact_root, clock=lambda: datetime.now(KST))
    games: list[GameBackfillSummary] = []
    grade_counts = {grade.value: 0 for grade in (ScriptGrade.A, ScriptGrade.B, ScriptGrade.C)}
    unscorable = {name.value: 0 for name in ComponentName}

    for candidate in candidates:
        pregame, postgame, loader_reasons = loader(candidate)
        reasons = tuple(dict.fromkeys(str(reason) for reason in loader_reasons))
        if candidate.official_status != "FINAL":
            reasons = tuple(dict.fromkeys((*reasons, candidate.official_status.lower())))
        if pregame is None or postgame is None:
            if not reasons:
                reasons = ("insufficient_evidence",)
            audit = _excluded_audit(candidate.game_id, reference_stats.content_hash, reasons, config)
            stored = store.write("audits", audit)
            games.append(_game_summary(audit, stored.path, stored.revision, "EXCLUDED", (), ()))
            for component in audit.component_scores:
                if not component.scorable:
                    unscorable[component.name.value] += 1
            continue
        if pregame.game_id != candidate.game_id or postgame.game_id != candidate.game_id:
            raise BackfillError(f"evidence game identity does not match manifest: {candidate.game_id}")
        if reasons:
            audit = _excluded_audit(candidate.game_id, reference_stats.content_hash, reasons, config)
            stored = store.write("audits", audit)
            games.append(_game_summary(audit, stored.path, stored.revision, "EXCLUDED", (), ()))
            for component in audit.component_scores:
                if not component.scorable:
                    unscorable[component.name.value] += 1
            continue
        audit = grade_game(pregame, postgame, reference_stats, config)
        pregame_stored = store.write("pregame", pregame)
        postgame_stored = store.write("postgame", postgame)
        audit_stored = store.write("audits", audit)
        status = "EXCLUDED" if audit.script_grade == ScriptGrade.EXCLUDED else "SCORED"
        if status == "SCORED":
            grade_counts[audit.script_grade.value] += 1
        for component in audit.component_scores:
            if not component.scorable:
                unscorable[component.name.value] += 1
        games.append(_game_summary(
            audit,
            audit_stored.path,
            audit_stored.revision,
            status,
            (pregame_stored.path, postgame_stored.path),
            (pregame_stored.revision, postgame_stored.revision),
        ))

    scored = sum(game.status == "SCORED" for game in games)
    return BackfillSummary(
        candidate_games=len(candidates),
        scored_games=scored,
        excluded_games=len(candidates) - scored,
        grade_counts=grade_counts,
        unscorable_components=unscorable,
        games=tuple(games),
    )


def _game_summary(
    audit: AuditArtifact,
    audit_path: Path,
    audit_revision: str,
    status: str,
    artifact_paths: Sequence[Path],
    artifact_revisions: Sequence[str],
) -> GameBackfillSummary:
    paths = {"audit": str(audit_path)}
    revisions = {"audit": audit_revision}
    if artifact_paths:
        paths.update({"pregame": str(artifact_paths[0]), "postgame": str(artifact_paths[1])})
        revisions.update({"pregame": artifact_revisions[0], "postgame": artifact_revisions[1]})
    return GameBackfillSummary(
        game_id=audit.game_id,
        status=status,
        script_grade=None if status == "EXCLUDED" else audit.script_grade.value,
        script_score=None if status == "EXCLUDED" else audit.script_score,
        primary_cause=None if audit.primary_cause is None else audit.primary_cause.value,
        secondary_tags=tuple(audit.secondary_tags),
        exclusion_reasons=tuple(audit.exclusion_reasons),
        pregame_revision=revisions.get("pregame", audit.pregame_revision),
        postgame_revision=revisions.get("postgame", audit.postgame_revision),
        audit_revision=audit_revision,
        artifact_paths=paths,
    )


def _excluded_audit(
    game_id: str,
    reference_revision: str,
    reasons: Sequence[str],
    config: ModelConfig,
) -> AuditArtifact:
    clean_reasons = tuple(dict.fromkeys(reason for reason in reasons if reason)) or ("insufficient_evidence",)
    components = [
        {
            "name": name.value,
            "score": None,
            "weight": weight,
            "scorable": False,
            "evidence": {"scorable": False, "reason": clean_reasons[0]},
        }
        for name, weight in _weights(config).items()
    ]
    placeholder = canonical_json_hash({"game_id": game_id, "reasons": clean_reasons})
    return AuditArtifact.model_validate({
        "schema_version": "2.0",
        "game_id": game_id,
        "pregame_revision": placeholder,
        "postgame_revision": placeholder,
        "reference_stats_revision": reference_revision,
        "component_scores": components,
        "script_score": 0.0,
        "script_grade": "EXCLUDED",
        "primary_cause": None,
        "secondary_tags": [],
        "market_results": [],
        "evidence": {
            "scorable_component_count": 0,
            "scorable_original_weight": 0,
            "minimum_scorable_components": config.audit.minimum_components,
            "minimum_original_weight": config.audit.minimum_original_weight,
            "sufficient_for_score": False,
            "primary_source_supported": False,
            "primary_source_inverted": False,
            "starter_collapse_inverted": False,
            "projected_survivor_inverted": False,
            "timing_inverted": False,
            "central_scenario_reversed": False,
            "side_supported": False,
            "scoring_environment_supported": False,
            "score_meets_a_threshold": False,
            "a_eligible": False,
            "a_ineligibility_reasons": list(clean_reasons),
        },
        "exclusion_reasons": list(clean_reasons),
    })


def _inventory_loader(
    inventory: Mapping[str, Any],
    reference_stats: ReferenceStatistics,
    *,
    source_cache: str | Path | None,
    session: str | Path | None,
) -> EvidenceLoader:
    rows = {row["game_id"]: row for row in inventory.get("games", ()) if isinstance(row, Mapping) and isinstance(row.get("game_id"), str)}
    cache = SourceSnapshotCache(source_cache) if source_cache is not None else None

    def load(candidate: ManifestGame):
        row = rows.get(candidate.game_id, {})
        pregame_payload = row.get("pregame_artifact")
        postgame_payload = row.get("postgame_artifact")
        pregame = PregameArtifact.model_validate(pregame_payload) if isinstance(pregame_payload, Mapping) else None
        postgame = PostgameArtifact.model_validate(postgame_payload) if isinstance(postgame_payload, Mapping) else None
        reasons = tuple(row.get("exclusion_reasons", ())) if isinstance(row.get("exclusion_reasons", ()), (list, tuple)) else ()
        selected = row.get("pregame_evidence", {}).get("selected") if isinstance(row.get("pregame_evidence"), Mapping) else None
        if pregame is None and selected is None:
            reasons = (*reasons, "missing_pregame_evidence")
        elif pregame is None:
            reasons = (*reasons, "pregame_artifact_unavailable")
        if postgame is None and cache is not None:
            try:
                postgame = _normalize_cached_postgame(cache, candidate, reference_stats)
            except (OSError, ValueError) as error:
                reasons = (*reasons, _postgame_reason(error))
        if session is not None and selected is None:
            reasons = (*reasons, "pregame_selection_missing_from_inventory")
        if not reasons and postgame is None:
            reasons = ("missing_official_postgame_evidence",)
        return pregame, postgame, reasons

    return load


def _normalize_cached_postgame(
    cache: SourceSnapshotCache,
    candidate: ManifestGame,
    reference_stats: ReferenceStatistics,
) -> PostgameArtifact:
    schedule_envelope = cache.read("naver", candidate.game_date, "_daily", "schedule")
    schedule = next(
        game for game in normalize_schedule(schedule_envelope.payload)
        if game.game_id == candidate.game_id
    )
    snapshots = []
    if schedule.official_status != "final":
        snapshots.append(SourceSnapshot(
            source_name="naver-schedule",
            source_url=schedule_envelope.endpoint,
            sha256=schedule_envelope.payload_hash,
            captured_at=schedule_envelope.fetched_at,
        ))
    record = None
    record_envelope = None
    if cache.exists("naver", candidate.game_date, candidate.game_id, "record"):
        record_envelope = cache.read("naver", candidate.game_date, candidate.game_id, "record")
        record = normalize_record(record_envelope.payload, schedule)
        snapshots.append(SourceSnapshot(
            source_name="naver-record",
            source_url=record_envelope.endpoint,
            sha256=record_envelope.payload_hash,
            captured_at=record_envelope.fetched_at,
        ))
    relay_events = None
    if cache.exists("naver", candidate.game_date, candidate.game_id, "relay"):
        relay_envelope = cache.read("naver", candidate.game_date, candidate.game_id, "relay")
        relay_events = normalize_relay(relay_envelope.payload, schedule)
        snapshots.append(SourceSnapshot(
            source_name="naver-relay",
            source_url=relay_envelope.endpoint,
            sha256=relay_envelope.payload_hash,
            captured_at=relay_envelope.fetched_at,
        ))
    source = Task6PostgameSource(
        schedule=schedule,
        record=record,
        relay_events=relay_events,
        snapshots=tuple(snapshots),
        completed_at=(record_envelope.fetched_at if record_envelope is not None else None),
    )
    return normalize_postgame(None, None, source, reference_stats)


def _postgame_reason(error: Exception) -> str:
    text = str(error).casefold()
    if "record" in text:
        return "missing_official_postgame_evidence"
    if "relay" in text or "play" in text:
        return "incomplete_play_by_play_evidence"
    return "postgame_normalization_failed"


def _load_inventory(path: str | Path | None) -> Mapping[str, Any]:
    if path is None:
        return {}
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise BackfillError(f"cannot read source inventory: {path}") from error
    if not isinstance(raw, Mapping):
        raise BackfillError("source inventory must be an object")
    return raw


def _weights(config: ModelConfig) -> dict[ComponentName, int]:
    names = {
        ComponentName.STARTER_SURVIVAL: "starter_survival",
        ComponentName.SCORING_ENVIRONMENT: "scoring_environment",
        ComponentName.SIDE_MARGIN: "side_margin",
        ComponentName.TRAFFIC_CREATION: "traffic_creation",
        ComponentName.RUN_CONVERSION: "run_conversion",
        ComponentName.BULLPEN_TIMING_EFFECT: "bullpen_timing_effect",
    }
    return {component: config.audit.component_weights[name] for component, name in names.items()}


def _dates(start: date, end: date):
    current = start
    while current <= end:
        yield current
        current += timedelta(days=1)


def _text(value: Any, label: str) -> str:
    if type(value) is not str or not value.strip():
        raise ValueError(f"{label} must be nonblank text")
    return value


def _hash(value: Any, label: str) -> str:
    value = _text(value, label)
    if len(value) != 71 or not value.startswith("sha256:") or any(character not in "0123456789abcdef" for character in value[7:]):
        raise ValueError(f"{label} must be a sha256 hash")
    return value


def _parse_kst(value: Any) -> datetime:
    parsed = datetime.fromisoformat(_text(value, "scheduled_first_pitch").replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(hours=9):
        raise ValueError("scheduled_first_pitch must use KST (+09:00)")
    return parsed


__all__ = [
    "AUDIT_WINDOW_END",
    "AUDIT_WINDOW_START",
    "EXPECTED_CANDIDATE_COUNT",
    "BackfillError",
    "BackfillSummary",
    "GameBackfillSummary",
    "ManifestGame",
    "backfill_audit",
    "build_manifest",
    "load_manifest",
]
