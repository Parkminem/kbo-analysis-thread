from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from datetime import date, datetime
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import tempfile
from typing import Any

from analysis_tools.model_v2.sources import canonical_json_hash
from analysis_tools.pregame_operations.visual import assess_visual_readiness
from analysis_tools.pregame_pipeline.bundle import (
    PITCH_NAMES,
    normalize_starter_profile,
)
from analysis_tools.pregame_pipeline.contracts import CanonicalSlate
from analysis_tools.pregame_pipeline.market_authority import (
    validate_market_authority,
)
from analysis_tools.pregame_pipeline.prepared_cache import (
    atomic_replace,
    canonical_json_bytes,
)


_MANIFEST_METADATA = frozenset({"status", "content_hash", "game_ids"})
_EXCLUSION_FIELDS = frozenset(
    {
        "game_id",
        "team_id",
        "player_id",
        "opponent_starter_id",
        "reason",
    }
)
_APPROVED_EXCLUSION_REASON = "approved_frozen_sample_exclusion"
_SOURCE_DOCUMENTS = (
    (
        "baseball-evidence.json",
        "baseball_evidence",
        "baseball-evidence-bundle.v1",
        "frozen_baseball_evidence",
    ),
    (
        "market-lines.json",
        "market_thresholds",
        "market-thresholds-bundle.v1",
        "market",
    ),
    (
        "game-context.json",
        "game_context",
        "game-context-bundle.v1",
        "park_weather",
    ),
)
_GAME_SCHEMAS = {
    "baseball_evidence": "baseball-evidence.v1",
    "market_thresholds": "market-thresholds.v1",
    "game_context": "game-context.v1",
}
_PROVENANCE_SOURCE_KINDS = {
    "baseball_evidence": frozenset(
        {
            "baseball_evidence",
            "bullpen",
            "batting_cycle",
            "frozen_baseball_evidence",
            "naver",
            "statiz",
            "statiz_batters",
        }
    ),
    "market_thresholds": frozenset({"market", "market_thresholds"}),
    "game_context": frozenset(
        {
            "defense",
            "defense_catcher",
            "game_context",
            "park_weather",
        }
    ),
}
_FRESHNESS_FIELDS = frozenset(
    {
        "as_of",
        "captured_at",
        "effective_date",
        "effective_at",
        "fetched_at",
        "generated_at",
        "observed_at",
        "updated_at",
    }
)
_MAX_SOURCE_JSON_BYTES = 16 * 1024 * 1024
_SOURCE_PACKAGE_FILENAMES = frozenset(
    {
        "visual-raw-response.json",
        "baseball-evidence.json",
        "market-lines.json",
        "game-context.json",
    }
)


@dataclass(frozen=True)
class VisualSourceFailure:
    player_id: str
    game_ids: tuple[str, ...]
    reason: str


@dataclass(frozen=True)
class CompileInputs:
    repository_root: Path
    game_date: date
    slate: CanonicalSlate
    reliable_player_ids: tuple[str, ...]
    visual_manifest: dict
    starter_profiles: dict
    baseball_evidence: dict
    market_thresholds: dict
    game_context: dict
    approved_exclusions: tuple[dict, ...]
    visual_source_failures: tuple[VisualSourceFailure, ...] = ()


@dataclass(frozen=True)
class CompiledSources:
    source_root: Path
    raw_response_path: Path
    baseball_evidence_path: Path
    market_path: Path
    context_path: Path
    content_hash: str
    package_hash: str


class SourcePackagePublicationError(RuntimeError):
    pass


def compile_operation_sources(inputs: CompileInputs) -> CompiledSources:
    _validate_game_date(inputs)
    assess_visual_readiness(inputs.visual_manifest, ())
    bindings = _player_bindings(inputs.slate)
    _validate_visual_game_binding(inputs)
    exclusions = _validated_exclusions(inputs, bindings)
    _require_raw_profiles(inputs, bindings)

    raw = _raw_response_document(inputs, exclusions)
    documents = _source_documents(inputs)
    root = (
        inputs.repository_root
        / "data"
        / "pregame"
        / inputs.game_date.isoformat()
        / "sources"
    )
    content_hash = canonical_json_hash(raw)
    paths = _write_documents(root, raw, documents)
    return CompiledSources(
        source_root=root,
        raw_response_path=paths[0],
        baseball_evidence_path=paths[1],
        market_path=paths[2],
        context_path=paths[3],
        content_hash=content_hash,
        package_hash=compiled_source_package_hash(root),
    )


def compiled_source_package_hash(root: Path) -> str:
    """Hash the complete four-file package; raw response hash stays separate."""

    root = Path(root)
    if root.is_symlink() or not root.is_dir():
        raise ValueError("compiled source package must be a directory")
    children = tuple(sorted(root.iterdir(), key=lambda path: path.name))
    if (
        {path.name for path in children} != _SOURCE_PACKAGE_FILENAMES
        or any(path.is_symlink() or not path.is_file() for path in children)
    ):
        raise ValueError("compiled source package is incomplete")
    return canonical_json_hash(
        [
            {
                "path": path.name,
                "content_hash": "sha256:"
                + hashlib.sha256(path.read_bytes()).hexdigest(),
            }
            for path in children
        ]
    )


def _validate_game_date(inputs: CompileInputs) -> None:
    if type(inputs.game_date) is not date:
        raise TypeError("game_date must be exactly date")
    if inputs.slate.game_date != inputs.game_date:
        raise ValueError("game date mismatch between compiler and slate")


def _player_bindings(slate: CanonicalSlate) -> dict[str, set[tuple[str, str, str]]]:
    bindings: dict[str, set[tuple[str, str, str]]] = defaultdict(set)
    for game in slate.games:
        for team, opponent in (
            (game.away, game.home_starter),
            (game.home, game.away_starter),
        ):
            for player in team.players:
                bindings[player.player_id].add(
                    (game.game_id, team.team_id, opponent.player_id)
                )
    return dict(bindings)


def _validate_visual_game_binding(inputs: CompileInputs) -> None:
    first_pitches = inputs.visual_manifest.get("game_first_pitches")
    if not isinstance(first_pitches, Mapping):
        raise ValueError("Visual manifest game_first_pitches are unavailable")
    games = {game.game_id: game for game in inputs.slate.games}
    if set(first_pitches) != set(games):
        raise ValueError("Visual game scope mismatch")
    for game_id in sorted(games):
        scheduled = games[game_id].scheduled_first_pitch
        if scheduled is None:
            raise ValueError(f"scheduled first pitch unavailable: {game_id}")
        try:
            manifest_pitch = datetime.fromisoformat(str(first_pitches[game_id]))
        except ValueError as error:
            raise ValueError(
                f"Visual first pitch is invalid: {game_id}"
            ) from error
        if manifest_pitch != scheduled:
            raise ValueError(f"Visual first pitch mismatch: {game_id}")


def _validated_exclusions(
    inputs: CompileInputs,
    bindings: Mapping[str, set[tuple[str, str, str]]],
) -> tuple[dict[str, Any], ...]:
    manifest_exclusions = inputs.visual_manifest.get("approved_exclusions")
    if not isinstance(manifest_exclusions, Mapping):
        raise ValueError("Visual manifest approved exclusions are unavailable")

    actual = set()
    normalized = []
    for row in inputs.approved_exclusions:
        if not isinstance(row, Mapping) or set(row) != _EXCLUSION_FIELDS:
            raise ValueError("approved exclusion fields are invalid")
        copied = deepcopy(dict(row))
        player_id = copied.get("player_id")
        if copied.get("reason") != _APPROVED_EXCLUSION_REASON:
            raise ValueError(
                f"approved exclusion reason is invalid: {player_id}"
            )
        identity = (
            copied.get("game_id"),
            copied.get("team_id"),
            player_id,
            copied.get("opponent_starter_id"),
        )
        if identity in actual:
            raise ValueError(f"duplicate approved exclusion: {player_id}")
        actual.add(identity)
        normalized.append(copied)

    expected = {
        (game_id, team_id, player_id, opponent_id)
        for player_id in manifest_exclusions
        for game_id, team_id, opponent_id in bindings.get(player_id, ())
    }
    if actual != expected:
        mismatched_ids = sorted(
            {
                str(identity[2])
                for identity in actual ^ expected
                if identity[2] is not None
            }
        )
        player_id = mismatched_ids[0] if mismatched_ids else "unknown"
        raise ValueError(
            "approved exclusion does not match canonical slate: "
            f"{player_id}"
        )

    for player_id, exclusion in manifest_exclusions.items():
        expected_game_ids = sorted(
            game_id for game_id, _, _ in bindings.get(player_id, ())
        )
        if exclusion.get("reason") != _APPROVED_EXCLUSION_REASON:
            raise ValueError(
                f"approved exclusion reason is invalid: {player_id}"
            )
        if exclusion.get("game_ids") != expected_game_ids:
            raise ValueError(
                "approved exclusion does not match canonical slate: "
                f"{player_id}"
            )
    return tuple(
        sorted(
            normalized,
            key=lambda row: (
                row["game_id"],
                row["team_id"],
                row["player_id"],
            ),
        )
    )


def _require_raw_profiles(
    inputs: CompileInputs,
    bindings: Mapping[str, set[tuple[str, str, str]]],
) -> None:
    reliable = tuple(inputs.reliable_player_ids)
    if len(reliable) != len(set(reliable)):
        raise ValueError("reliable_player_ids must be unique")
    manifest_exclusions = set(
        inputs.visual_manifest.get("approved_exclusions", ())
    )
    failed_ids = set()
    for failure in inputs.visual_source_failures:
        if not isinstance(failure, VisualSourceFailure):
            raise TypeError(
                "visual_source_failures must contain VisualSourceFailure"
            )
        if (
            not isinstance(failure.player_id, str)
            or not failure.player_id
            or failure.player_id in failed_ids
            or failure.reason != "raw_profile_unavailable"
        ):
            raise ValueError("Visual source failure contract is invalid")
        expected_game_ids = tuple(
            sorted(
                game_id
                for game_id, _team_id, _starter_id
                in bindings.get(failure.player_id, ())
            )
        )
        if (
            failure.game_ids != tuple(sorted(set(failure.game_ids)))
            or failure.game_ids != expected_game_ids
        ):
            raise ValueError("Visual source failure game scope mismatch")
        failed_ids.add(failure.player_id)
    represented = set(reliable) | manifest_exclusions | failed_ids
    if represented != set(bindings) or set(reliable) & manifest_exclusions:
        raise ValueError("Visual coverage mismatch")
    if (
        failed_ids & set(reliable)
        or failed_ids & manifest_exclusions
    ):
        raise ValueError("Visual source failure coverage overlaps")
    failed_readiness = assess_visual_readiness(
        inputs.visual_manifest,
        tuple(sorted(failed_ids)),
    )
    if (
        failed_readiness.raw_ready_ids
        or failed_readiness.approved_exclusion_ids
    ):
        raise ValueError(
            "Visual source failure cannot replace ready evidence"
        )

    readiness = assess_visual_readiness(
        inputs.visual_manifest,
        tuple(sorted(set(reliable) | manifest_exclusions)),
    )
    raw_ready = set(readiness.raw_ready_ids)
    missing = sorted(set(reliable) - raw_ready)
    if missing:
        raise ValueError(f"raw Visual profile unavailable: {missing[0]}")


def _raw_response_document(
    inputs: CompileInputs,
    exclusions: tuple[dict[str, Any], ...],
) -> dict[str, Any]:
    batters = {
        player_id: _raw_batter(
            player_id,
            inputs.visual_manifest["players"][player_id],
        )
        for player_id in sorted(inputs.reliable_player_ids)
    }
    starters = _raw_starters(inputs)
    observed_values = [
        _aware_datetime(
            row.get("observed_at"),
            f"batter observed_at is invalid: {player_id}",
        )
        for player_id, row in batters.items()
    ] + [
        _aware_datetime(
            row.get("observed_at"),
            f"starter observed_at is invalid: {player_id}",
        )
        for player_id, row in starters.items()
    ]
    if not observed_values:
        raise ValueError("at least one raw Visual profile is required")
    return {
        "schema_version": "raw-response-evidence.v1",
        "source_kind": "visual_batter",
        "game_date": inputs.game_date.isoformat(),
        "observed_at": max(observed_values).isoformat(),
        "batters": batters,
        "starters": starters,
        "approved_exclusions": list(exclusions),
        "source_failures": [
            {
                "player_id": failure.player_id,
                "game_ids": list(failure.game_ids),
                "reason": failure.reason,
            }
            for failure in inputs.visual_source_failures
        ],
    }


def _raw_batter(
    player_id: str,
    manifest_row: Mapping[str, Any],
) -> dict[str, Any]:
    profile = {
        key: deepcopy(value)
        for key, value in manifest_row.items()
        if key not in _MANIFEST_METADATA
    }
    translated = []
    seen = set()
    for row in profile["stuffStats"]:
        item = deepcopy(dict(row))
        item["stuff"] = PITCH_NAMES.get(item["stuff"], item["stuff"])
        if item["stuff"] in seen:
            raise ValueError(
                f"duplicate translated pitch label: {player_id}"
            )
        seen.add(item["stuff"])
        translated.append(item)
    profile["stuffStats"] = translated
    return profile


def _raw_starters(inputs: CompileInputs) -> dict[str, dict[str, Any]]:
    result = {}
    for game in inputs.slate.games:
        for team, starter in (
            (game.away, game.away_starter),
            (game.home, game.home_starter),
        ):
            if starter.player_id in result:
                continue
            try:
                raw = deepcopy(inputs.starter_profiles[starter.player_id])
            except KeyError as error:
                raise ValueError(
                    f"starter profile unavailable: {starter.player_id}"
                ) from error
            _validate_starter_source(raw, game, team.team_id, starter)
            normalized = normalize_starter_profile(
                raw,
                {
                    "player_id": starter.player_id,
                    "team_id": team.team_id,
                    "name": starter.name,
                    "handedness": starter.hand,
                },
            )
            full_mix = _translated_pitch_mix(
                normalized["full_pitch_mix"],
                player_id=starter.player_id,
                require_velocity=False,
            )
            velocity_mix = _translated_pitch_mix(
                normalized["top3_velocity_mix"],
                player_id=starter.player_id,
                require_velocity=True,
            )
            normalized.pop("pitch_mix", None)
            normalized.pop("top3_velocity_mix", None)
            normalized["full_pitch_mix"] = full_mix
            normalized["top_three_velocity_mix"] = velocity_mix
            result[starter.player_id] = normalized
    return result


def _validate_starter_source(raw, game, team_id, starter) -> None:
    if not isinstance(raw, Mapping):
        raise TypeError(f"starter profile must be a mapping: {starter.player_id}")
    expected = {
        "player_id": starter.player_id,
        "team_id": team_id,
        "name": starter.name,
        "handedness": starter.hand,
    }
    for field, value in expected.items():
        if raw.get(field) != value:
            raise ValueError(
                f"starter {field} mismatch: {starter.player_id}"
            )
    if raw.get("game_id") != game.game_id:
        raise ValueError(f"starter game_id mismatch: {starter.player_id}")
    if "observed_at" not in raw:
        raise ValueError("starter observed_at is required")
    observed_at = _aware_datetime(
        raw["observed_at"],
        "starter observed_at must be timezone-aware",
    )
    first_pitch = game.scheduled_first_pitch
    if first_pitch is None:
        raise ValueError(f"scheduled first pitch unavailable: {game.game_id}")
    if observed_at >= first_pitch:
        raise ValueError(
            "starter observed_at must be strictly before first pitch: "
            f"{starter.player_id}"
        )


def _translated_pitch_mix(
    rows: list[dict[str, Any]],
    *,
    player_id: str,
    require_velocity: bool,
) -> list[dict[str, Any]]:
    result = []
    seen = set()
    for row in rows:
        item = deepcopy(dict(row))
        item["pitch_type"] = PITCH_NAMES.get(
            item["pitch_type"],
            item["pitch_type"],
        )
        if item["pitch_type"] in seen:
            raise ValueError(
                f"duplicate translated starter pitch: {player_id}"
            )
        seen.add(item["pitch_type"])
        usage = item.get("usage")
        if (
            type(usage) not in (int, float)
            or type(usage) is bool
            or not math.isfinite(float(usage))
            or usage < 0
        ):
            raise ValueError(f"starter pitch usage is invalid: {player_id}")
        if require_velocity:
            velocity = item.get("velocity_kph")
            if (
                type(velocity) not in (int, float)
                or type(velocity) is bool
                or not math.isfinite(float(velocity))
                or velocity <= 0
            ):
                raise ValueError(
                    f"starter pitch velocity is invalid: {player_id}"
                )
        result.append(item)
    return result


def _source_documents(
    inputs: CompileInputs,
) -> tuple[tuple[str, dict[str, Any]], ...]:
    games = {game.game_id: game for game in inputs.slate.games}
    first_pitches = []
    for game in games.values():
        if game.scheduled_first_pitch is None:
            raise ValueError(
                f"scheduled first pitch unavailable: {game.game_id}"
            )
        first_pitches.append(game.scheduled_first_pitch)
    source_cutoff = min(first_pitches)
    documents = []
    for filename, attribute, schema, source_kind in _SOURCE_DOCUMENTS:
        raw = getattr(inputs, attribute)
        if not isinstance(raw, Mapping):
            raise TypeError(f"{attribute} must be a mapping")
        document = deepcopy(dict(raw))
        if document.get("schema_version") != schema:
            raise ValueError(f"{attribute} schema mismatch")
        if document.get("game_date") != inputs.game_date.isoformat():
            raise ValueError(f"{attribute} game date mismatch")
        observed_at = _aware_datetime(
            document.get("observed_at"),
            f"{attribute} observed_at must be timezone-aware",
        )
        if observed_at >= source_cutoff:
            raise ValueError(
                f"{attribute} observed_at must be strictly before first pitch"
            )
        _validate_source_provenance(
            document,
            attribute=attribute,
            cutoff=source_cutoff,
        )
        rows = document.get("games")
        if not isinstance(rows, list):
            raise ValueError(f"{attribute} games must be a list")
        document_game_ids = [
            row.get("game_id") for row in rows if isinstance(row, Mapping)
        ]
        if (
            len(document_game_ids) != len(rows)
            or len(document_game_ids) != len(set(document_game_ids))
            or set(document_game_ids) != set(games)
        ):
            raise ValueError(f"{attribute} game scope mismatch")
        existing_kind = document.get("source_kind")
        if existing_kind not in (None, source_kind):
            raise ValueError(f"{attribute} source_kind mismatch")
        rows_by_id = {row["game_id"]: row for row in rows}
        for game_id in sorted(games):
            game = games[game_id]
            _validate_source_game(
                rows_by_id[game_id],
                game,
                attribute=attribute,
            )
            _validate_nested_timestamps(
                rows_by_id[game_id],
                cutoff=game.scheduled_first_pitch,
                attribute=attribute,
            )
        document["source_kind"] = source_kind
        documents.append((filename, document))
    return tuple(documents)


def _validate_source_provenance(
    document: Mapping[str, Any],
    *,
    attribute: str,
    cutoff: datetime,
) -> None:
    provenance = document.get("source_provenance")
    if not isinstance(provenance, Mapping):
        raise ValueError(f"{attribute} source_provenance must be a mapping")
    selected = provenance.get("selected_sources")
    if (
        not isinstance(selected, Sequence)
        or isinstance(selected, (str, bytes, bytearray))
        or not selected
    ):
        raise ValueError(
            f"{attribute} selected_sources must be a non-empty sequence"
        )
    allowed = _PROVENANCE_SOURCE_KINDS[attribute]
    for row in selected:
        if not isinstance(row, Mapping):
            raise ValueError(
                f"{attribute} selected source must be a mapping"
            )
        source_kind = row.get("source_kind")
        normalized_kind = (
            source_kind.casefold().replace("-", "_")
            if isinstance(source_kind, str)
            else None
        )
        if normalized_kind not in allowed:
            raise ValueError(
                f"{attribute} provenance source_kind is invalid"
            )
        _aware_datetime(
            row.get("observed_at"),
            f"{attribute} nested observed_at must be timezone-aware",
        )
    _validate_nested_timestamps(
        provenance,
        cutoff=cutoff,
        attribute=attribute,
    )


def _validate_source_game(row, game, *, attribute: str) -> None:
    if not isinstance(row, Mapping):
        raise ValueError(f"{attribute} game must be a mapping")
    if row.get("schema_version") != _GAME_SCHEMAS[attribute]:
        raise ValueError(
            f"{attribute} game schema mismatch: {game.game_id}"
        )
    for field, expected in (
        ("game_id", game.game_id),
        ("away_team_id", game.away.team_id),
        ("home_team_id", game.home.team_id),
    ):
        if row.get(field) != expected:
            raise ValueError(
                f"{attribute} {field} mismatch: {game.game_id}"
            )

    if attribute == "baseball_evidence":
        _validate_baseball_game(row, game)
    elif attribute == "market_thresholds":
        thresholds = row.get("thresholds")
        if not isinstance(thresholds, Mapping):
            raise ValueError(
                "market_thresholds thresholds must be a mapping: "
                f"{game.game_id}"
            )
        _validate_finite_contract(thresholds, "market thresholds")
        validate_market_authority(
            thresholds,
            row.get("provenance"),
            game_id=game.game_id,
            away_team_id=game.away.team_id,
            home_team_id=game.home.team_id,
        )
    else:
        if not isinstance(row.get("context"), Mapping):
            raise ValueError(
                f"game_context context must be a mapping: {game.game_id}"
            )


def _validate_baseball_game(row: Mapping[str, Any], game) -> None:
    for side_name, team, starter in (
        ("away", game.away, game.away_starter),
        ("home", game.home, game.home_starter),
    ):
        side = row.get(side_name)
        if not isinstance(side, Mapping):
            raise ValueError(
                f"baseball_evidence {side_name} must be a mapping: "
                f"{game.game_id}"
            )
        for component in ("hitters", "starter", "bullpen"):
            if not isinstance(side.get(component), Mapping):
                raise ValueError(
                    f"baseball_evidence {side_name} {component} "
                    f"must be a mapping: {game.game_id}"
                )
        for component in (
            "lineup",
            "hitters",
            "visual",
            "batting_cycle",
            "bullpen",
        ):
            payload = side.get(component)
            if (
                isinstance(payload, Mapping)
                and payload.get("team_id") != team.team_id
            ):
                raise ValueError(
                    f"baseball_evidence {side_name} {component} "
                    f"team_id mismatch: {game.game_id}"
                )
        starter_payload = side["starter"]
        for component in ("identity", "profile"):
            payload = starter_payload.get(component)
            if not isinstance(payload, Mapping):
                raise ValueError(
                    f"baseball_evidence {side_name} starter {component} "
                    f"must be a mapping: {game.game_id}"
                )
            expected = {
                "player_id": starter.player_id,
                "team_id": team.team_id,
                "name": starter.name,
                "handedness": starter.hand,
            }
            for field, value in expected.items():
                if payload.get(field) != value:
                    raise ValueError(
                        f"baseball_evidence {side_name} starter "
                        f"{component} {field} mismatch: {game.game_id}"
                    )


def _validate_finite_contract(value: Any, label: str) -> None:
    if isinstance(value, Mapping):
        for item in value.values():
            _validate_finite_contract(item, label)
        return
    if isinstance(value, Sequence) and not isinstance(
        value,
        (str, bytes, bytearray),
    ):
        for item in value:
            _validate_finite_contract(item, label)
        return
    if type(value) in (int, float) and not math.isfinite(float(value)):
        raise ValueError(f"{label} numbers must be finite")


def _validate_nested_timestamps(
    value: Any,
    *,
    cutoff: datetime,
    attribute: str,
) -> None:
    if isinstance(value, Mapping):
        for field, item in value.items():
            if field == "source_timestamps":
                if not isinstance(item, Mapping):
                    raise ValueError(
                        f"{attribute} source_timestamps must be a mapping"
                    )
                for timestamp in item.values():
                    _validate_nested_timestamp(
                        timestamp,
                        field="source timestamp",
                        cutoff=cutoff,
                        attribute=attribute,
                    )
            elif field in _FRESHNESS_FIELDS:
                _validate_nested_timestamp(
                    item,
                    field=field,
                    cutoff=cutoff,
                    attribute=attribute,
                )
            else:
                _validate_nested_timestamps(
                    item,
                    cutoff=cutoff,
                    attribute=attribute,
                )
    elif isinstance(value, Sequence) and not isinstance(
        value,
        (str, bytes, bytearray),
    ):
        for item in value:
            _validate_nested_timestamps(
                item,
                cutoff=cutoff,
                attribute=attribute,
            )


def _validate_nested_timestamp(
    value: Any,
    *,
    field: str,
    cutoff: datetime,
    attribute: str,
) -> None:
    observed_at = _aware_datetime(
        value,
        f"{attribute} nested {field} must be timezone-aware",
    )
    if observed_at >= cutoff:
        raise ValueError(
            f"{attribute} nested {field} must be strictly before first pitch"
        )


def _aware_datetime(value: Any, label: str) -> datetime:
    if type(value) is not str:
        raise ValueError(label)
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as error:
        raise ValueError(label) from error
    if parsed.utcoffset() is None:
        raise ValueError(label)
    return parsed


def _write_documents(
    root: Path,
    raw: dict[str, Any],
    documents: tuple[tuple[str, dict[str, Any]], ...],
) -> tuple[Path, ...]:
    payloads = (("visual-raw-response.json", raw), *documents)
    materialized = tuple(
        (filename, _bounded_canonical_json_bytes(payload, filename))
        for filename, payload in payloads
    )
    _publish_source_package(root, materialized)
    return tuple(root / filename for filename, _ in materialized)


def _bounded_canonical_json_bytes(
    payload: dict[str, Any],
    filename: str,
) -> bytes:
    _validate_finite_contract(payload, f"{filename} JSON")
    try:
        data = canonical_json_bytes(payload)
    except (OverflowError, RecursionError, TypeError, ValueError) as error:
        raise ValueError(f"{filename} is not valid JSON") from error
    if len(data) > _MAX_SOURCE_JSON_BYTES:
        raise ValueError(f"{filename} exceeds size limit")
    try:
        decoded = json.loads(
            data.decode("utf-8"),
            parse_constant=_reject_json_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
        raise ValueError(f"{filename} is not strict JSON") from error
    if not isinstance(decoded, dict):
        raise ValueError(f"{filename} root must be a JSON object")
    return data


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"non-finite JSON number: {value}")


def _publish_source_package(
    root: Path,
    payloads: tuple[tuple[str, bytes], ...],
) -> None:
    parent = root.parent
    parent.mkdir(parents=True, exist_ok=True)
    staging = Path(
        tempfile.mkdtemp(
            dir=parent,
            prefix=".sources.",
            suffix=".tmp",
        )
    )
    backup = parent / f"{staging.name}.backup"
    prior_moved = False
    promoted = False
    durable_success = False
    try:
        for filename, data in payloads:
            atomic_replace(staging / filename, data)
        _fsync_directory(staging)

        if root.exists():
            if root.is_symlink() or not root.is_dir():
                raise ValueError("existing source package must be a directory")
            _replace_directory(root, backup)
            prior_moved = True
        _replace_directory(staging, root)
        promoted = True
        _fsync_directory(parent)
        durable_success = True
    except BaseException as publication_error:
        rollback_errors: list[BaseException] = []
        if promoted:
            try:
                _replace_directory(root, staging)
            except BaseException as error:
                rollback_errors.append(error)
            else:
                promoted = False
        if prior_moved and not promoted:
            try:
                _replace_directory(backup, root)
            except BaseException as error:
                rollback_errors.append(error)
            else:
                prior_moved = False
                try:
                    _fsync_directory(parent)
                except BaseException as error:
                    rollback_errors.append(error)

        cleanup_error = None
        if _path_exists(staging):
            try:
                _remove_directory_verified(staging, "staging")
            except BaseException as error:
                cleanup_error = error

        failures = [publication_error, *rollback_errors]
        if cleanup_error is not None:
            failures.append(cleanup_error)
        if rollback_errors:
            if prior_moved and _path_exists(backup):
                message = (
                    "prior source package restoration failed; "
                    f"recovery backup preserved at {backup}"
                )
            else:
                message = (
                    "source package rollback durability failed; "
                    f"prior package remains at {root}"
                )
            if cleanup_error is not None:
                message += f"; staging cleanup failed at {staging}"
            raise SourcePackagePublicationError(message) from _failure_group(
                "source package publication and rollback failures",
                failures,
            )
        if cleanup_error is not None:
            raise SourcePackagePublicationError(
                "source package publication failed and staging cleanup failed; "
                f"retained staging path: {staging}"
            ) from _failure_group(
                "source package publication and cleanup failures",
                failures,
            )
        raise

    if not durable_success:
        raise AssertionError("source package publication did not become durable")
    if _path_exists(backup):
        try:
            _remove_directory_verified(backup, "recovery backup")
        except BaseException as error:
            raise SourcePackagePublicationError(
                f"source package is durable at {root}, but recovery backup "
                f"cleanup failed; recovery evidence remains at {backup}"
            ) from error


def _path_exists(path: Path) -> bool:
    return os.path.lexists(path)


def _remove_directory_verified(path: Path, label: str) -> None:
    try:
        shutil.rmtree(path)
    except BaseException as error:
        raise SourcePackagePublicationError(
            f"{label} cleanup failed at {path}"
        ) from error
    if _path_exists(path):
        raise SourcePackagePublicationError(
            f"{label} cleanup failed; retained path: {path}"
        )


def _failure_group(
    label: str,
    failures: list[BaseException],
) -> BaseException:
    if len(failures) == 1:
        return failures[0]
    return BaseExceptionGroup(label, failures)


def _replace_directory(source: Path, destination: Path) -> None:
    os.replace(source, destination)


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
