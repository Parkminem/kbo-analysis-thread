from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from datetime import date, datetime
import math
from pathlib import Path
from typing import Any

from analysis_tools.model_v2.sources import canonical_json_hash
from analysis_tools.pregame_operations.visual import assess_visual_readiness
from analysis_tools.pregame_pipeline.bundle import (
    PITCH_NAMES,
    normalize_starter_profile,
)
from analysis_tools.pregame_pipeline.contracts import CanonicalSlate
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


@dataclass(frozen=True)
class CompiledSources:
    source_root: Path
    raw_response_path: Path
    baseball_evidence_path: Path
    market_path: Path
    context_path: Path
    content_hash: str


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
    paths = _write_documents(root, raw, documents)
    return CompiledSources(
        source_root=root,
        raw_response_path=paths[0],
        baseball_evidence_path=paths[1],
        market_path=paths[2],
        context_path=paths[3],
        content_hash=canonical_json_hash(raw),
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
    represented = set(reliable) | manifest_exclusions
    if represented != set(bindings) or set(reliable) & manifest_exclusions:
        raise ValueError("Visual coverage mismatch")

    readiness = assess_visual_readiness(
        inputs.visual_manifest,
        tuple(sorted(represented)),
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
        datetime.fromisoformat(str(row["observed_at"]))
        for row in batters.values()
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
    game_ids = {game.game_id for game in inputs.slate.games}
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
        rows = document.get("games")
        if not isinstance(rows, list):
            raise ValueError(f"{attribute} games must be a list")
        document_game_ids = [
            row.get("game_id") for row in rows if isinstance(row, Mapping)
        ]
        if (
            len(document_game_ids) != len(rows)
            or len(document_game_ids) != len(set(document_game_ids))
            or set(document_game_ids) != game_ids
        ):
            raise ValueError(f"{attribute} game scope mismatch")
        existing_kind = document.get("source_kind")
        if existing_kind not in (None, source_kind):
            raise ValueError(f"{attribute} source_kind mismatch")
        document["source_kind"] = source_kind
        documents.append((filename, document))
    return tuple(documents)


def _write_documents(
    root: Path,
    raw: dict[str, Any],
    documents: tuple[tuple[str, dict[str, Any]], ...],
) -> tuple[Path, ...]:
    payloads = (("visual-raw-response.json", raw), *documents)
    paths = []
    for filename, payload in payloads:
        path = root / filename
        atomic_replace(path, canonical_json_bytes(payload))
        paths.append(path)
    return tuple(paths)
