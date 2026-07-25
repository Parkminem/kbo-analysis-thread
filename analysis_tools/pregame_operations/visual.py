from __future__ import annotations

from collections.abc import Iterable, Mapping
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
import math
from typing import Any

from analysis_tools.model_v2.sources import canonical_json_hash


REQUIRED_VELOCITY_BANDS = {"~120", "120~135", "135~150", "150+"}
MAX_SEASON_PROFILE_AGE_DAYS = 15
APPROVED_EXCLUSION_REASONS = frozenset(
    {"approved_frozen_sample_exclusion"}
)
_MANIFEST_ROW_FIELDS = frozenset({"status", "content_hash", "game_ids"})
_APPROVED_EXCLUSION_FIELDS = frozenset(
    {"player_id", "reason", "game_ids"}
)
_MANIFEST_FIELDS = frozenset(
    {
        "schema_version",
        "game_first_pitches",
        "players",
        "approved_exclusions",
        "manifest_hash",
    }
)


@dataclass(frozen=True)
class Readiness:
    ready: bool
    required_ids: tuple[str, ...]
    raw_ready_ids: tuple[str, ...]
    approved_exclusion_ids: tuple[str, ...]
    weighted_only_ids: tuple[str, ...]
    missing_ids: tuple[str, ...]


@dataclass(frozen=True)
class SourceWorkItem:
    source_kind: str
    player_id: str
    game_ids: tuple[str, ...]
    reason: str
    attempt: int = 0


def classify_profile(profile: Mapping[str, Any]) -> str:
    stuff = profile.get("stuffStats")
    velocity = profile.get("velocityAvg")
    weighted = (
        profile.get("pitch_avg") is not None
        and profile.get("velocity_avg") is not None
    )
    has_source_evidence = (
        isinstance(stuff, list)
        and bool(stuff)
        and isinstance(velocity, list)
        and bool(velocity)
    ) or weighted
    if "season" not in profile:
        return "missing"
    if type(profile["season"]) is not int:
        if has_source_evidence:
            raise ValueError("Visual profile season must be an integer")
        return "missing"
    if isinstance(stuff, list) and stuff and isinstance(velocity, list) and velocity:
        return "raw_ready"
    if weighted:
        return "weighted_only"
    return "missing"


def build_visual_manifest(
    players: Mapping[str, Mapping[str, Any]],
    *,
    player_game_ids: Mapping[str, Iterable[str]],
    game_first_pitches: Mapping[str, datetime | str],
    approved_exclusions: (
        Mapping[str, Any] | Iterable[Mapping[str, Any]] | None
    ) = None,
) -> dict[str, Any]:
    if not isinstance(players, Mapping):
        raise TypeError("players must be a mapping")
    first_pitches = _normalize_first_pitches(game_first_pitches)
    relationships = _normalize_player_game_ids(
        player_game_ids,
        known_game_ids=set(first_pitches),
    )
    exclusions = _approved_exclusions(
        approved_exclusions,
        relationships=relationships,
        known_game_ids=set(first_pitches),
    )
    overlap = set(players) & set(exclusions)
    if overlap:
        raise ValueError(
            "approved exclusion cannot replace supplied source evidence: "
            + ", ".join(sorted(overlap))
        )

    manifest_players: dict[str, dict[str, Any]] = {}
    for player_id in sorted(players):
        _validate_player_id(player_id)
        profile = players[player_id]
        if not isinstance(profile, Mapping):
            raise TypeError(f"Visual profile for {player_id} must be a mapping")
        reserved = _MANIFEST_ROW_FIELDS & set(profile)
        if reserved:
            raise ValueError(
                f"Visual source for {player_id} contains reserved fields: "
                + ", ".join(sorted(reserved))
            )
        game_ids = _relationship_for(player_id, relationships)
        source = deepcopy(dict(profile))
        row = {
            **source,
            "status": classify_profile(source),
            "content_hash": None,
            "game_ids": list(game_ids),
        }
        _validate_evidence_row(
            player_id,
            row,
            first_pitches=first_pitches,
            verify_hash=False,
        )
        row["content_hash"] = canonical_json_hash(source)
        _validate_evidence_row(
            player_id,
            row,
            first_pitches=first_pitches,
        )
        manifest_players[player_id] = row

    manifest_exclusions = {
        player_id: deepcopy(exclusions[player_id])
        for player_id in sorted(exclusions)
    }
    body: dict[str, Any] = {
        "schema_version": "visual-manifest.v2",
        "game_first_pitches": {
            game_id: first_pitches[game_id].isoformat()
            for game_id in sorted(first_pitches)
        },
        "players": manifest_players,
        "approved_exclusions": manifest_exclusions,
    }
    manifest = {**body, "manifest_hash": canonical_json_hash(body)}
    _validate_visual_manifest(manifest)
    return manifest


def assess_visual_readiness(
    manifest: Mapping[str, Any],
    required_player_ids: Iterable[str],
) -> Readiness:
    players, exclusions, _ = _validate_visual_manifest(manifest)
    required = _player_id_set(required_player_ids, label="required_player_ids")

    raw_ready = []
    approved = []
    weighted_only = []
    missing = []
    for player_id in sorted(required):
        row = players.get(player_id)
        status = row["status"] if row is not None else "missing"
        if status == "raw_ready":
            raw_ready.append(player_id)
        elif player_id in exclusions:
            approved.append(player_id)
        elif status == "weighted_only":
            weighted_only.append(player_id)
        else:
            missing.append(player_id)

    return Readiness(
        ready=not weighted_only and not missing,
        required_ids=tuple(sorted(required)),
        raw_ready_ids=tuple(raw_ready),
        approved_exclusion_ids=tuple(approved),
        weighted_only_ids=tuple(weighted_only),
        missing_ids=tuple(missing),
    )


def build_visual_work_queue(
    *,
    mode: str,
    manifest: Mapping[str, Any],
    player_game_ids: Mapping[str, Iterable[str]],
    final_player_ids: Iterable[str] = (),
    added_player_ids: Iterable[str] = (),
    starter_changed: bool = False,
    expected_player_ids: Iterable[str] = (),
    candidate_player_ids: Iterable[str] = (),
) -> tuple[SourceWorkItem, ...]:
    if mode not in {"prepare", "final"}:
        raise ValueError("mode must be 'prepare' or 'final'")
    if type(starter_changed) is not bool:
        raise ValueError("starter_changed must be exactly bool")

    final = _player_id_set(final_player_ids, label="final_player_ids")
    added = _player_id_set(added_player_ids, label="added_player_ids")
    expected = _player_id_set(
        expected_player_ids,
        label="expected_player_ids",
    )
    candidates = _player_id_set(
        candidate_player_ids,
        label="candidate_player_ids",
    )
    if mode == "final":
        if not added <= final:
            raise ValueError(
                "added_player_ids must be a subset of final_player_ids"
            )
        if expected or candidates:
            raise ValueError(
                "final mode is delta-only and rejects prepare player scope"
            )
    if mode == "prepare":
        needed = expected | candidates
    elif starter_changed:
        needed = final
    else:
        needed = added

    readiness = assess_visual_readiness(manifest, needed)
    ready = set(readiness.raw_ready_ids) | set(
        readiness.approved_exclusion_ids
    )
    first_pitches = manifest["game_first_pitches"]
    relationships = _normalize_player_game_ids(
        player_game_ids,
        known_game_ids=set(first_pitches),
    )
    for player_id, exclusion in manifest["approved_exclusions"].items():
        if (
            tuple(exclusion["game_ids"])
            != _relationship_for(player_id, relationships)
        ):
            raise ValueError(
                f"Visual game relationship mismatch for {player_id}"
            )
    for player_id in sorted(needed):
        game_ids = _relationship_for(player_id, relationships)
        evidence = manifest["players"].get(player_id)
        if evidence is None:
            evidence = manifest["approved_exclusions"].get(player_id)
        if evidence is not None and tuple(evidence["game_ids"]) != game_ids:
            raise ValueError(
                f"Visual game relationship mismatch for {player_id}"
            )
    return tuple(
        SourceWorkItem(
            source_kind="visual_batter",
            player_id=player_id,
            game_ids=_relationship_for(player_id, relationships),
            reason="raw_profile_missing",
        )
        for player_id in sorted(needed - ready)
    )


def _validate_visual_manifest(
    manifest: Mapping[str, Any],
) -> tuple[
    Mapping[str, Mapping[str, Any]],
    Mapping[str, Mapping[str, Any]],
    Mapping[str, datetime],
]:
    if not isinstance(manifest, Mapping):
        raise TypeError("manifest must be a mapping")
    _validate_json_document(manifest, label="visual manifest")
    if set(manifest) != _MANIFEST_FIELDS:
        raise ValueError("visual manifest fields are invalid")

    body = {
        key: manifest[key]
        for key in (
            "schema_version",
            "game_first_pitches",
            "players",
            "approved_exclusions",
        )
    }
    if manifest.get("manifest_hash") != canonical_json_hash(body):
        raise ValueError("visual manifest hash mismatch")
    if manifest.get("schema_version") != "visual-manifest.v2":
        raise ValueError("visual manifest schema_version is invalid")

    first_pitches = _normalize_first_pitches(
        manifest.get("game_first_pitches")
    )
    normalized_first_pitches = {
        game_id: first_pitches[game_id].isoformat()
        for game_id in sorted(first_pitches)
    }
    if manifest["game_first_pitches"] != normalized_first_pitches:
        raise ValueError("visual manifest first pitches are not canonical")

    players = manifest.get("players")
    if not isinstance(players, Mapping):
        raise ValueError("visual manifest players must be a mapping")
    if list(players) != sorted(players):
        raise ValueError("visual manifest players must be sorted")
    for player_id, row in players.items():
        _validate_player_id(player_id)
        _validate_evidence_row(
            player_id,
            row,
            first_pitches=first_pitches,
        )

    exclusions = manifest.get("approved_exclusions")
    if not isinstance(exclusions, Mapping):
        raise ValueError(
            "visual manifest approved_exclusions must be a mapping"
        )
    if list(exclusions) != sorted(exclusions):
        raise ValueError("visual manifest approved exclusions must be sorted")
    for player_id, row in exclusions.items():
        _validate_player_id(player_id)
        if player_id in players:
            raise ValueError(
                "approved exclusion cannot be raw Visual evidence: "
                f"{player_id}"
            )
        _validate_exclusion_row(
            player_id,
            row,
            known_game_ids=set(first_pitches),
        )

    return players, exclusions, first_pitches


def _validate_evidence_row(
    expected_player_id: str,
    row: Mapping[str, Any],
    *,
    first_pitches: Mapping[str, datetime],
    verify_hash: bool = True,
) -> None:
    if not isinstance(row, Mapping):
        raise ValueError(
            f"Visual manifest row for {expected_player_id} must be a mapping"
        )
    if row.get("player_id") != expected_player_id:
        raise ValueError(
            f"Visual player identity mismatch: {expected_player_id}"
        )
    game_ids = _canonical_manifest_game_ids(
        row.get("game_ids"),
        label=f"{expected_player_id}.game_ids",
        known_game_ids=set(first_pitches),
    )
    source = {
        key: deepcopy(value)
        for key, value in row.items()
        if key not in _MANIFEST_ROW_FIELDS
    }
    _validate_json_document(
        source,
        label=f"Visual source for {expected_player_id}",
    )
    observed = _aware_datetime(
        source.get("observed_at"),
        label=f"{expected_player_id}.observed_at",
    )
    for game_id in game_ids:
        first_pitch = first_pitches[game_id]
        if observed >= first_pitch:
            raise ValueError(
                f"{expected_player_id} observed_at must be strictly before "
                f"first pitch for {game_id}"
            )
        observed_on_game_clock = observed.astimezone(first_pitch.tzinfo)
        age_days = (
            first_pitch.date() - observed_on_game_clock.date()
        ).days
        if age_days > MAX_SEASON_PROFILE_AGE_DAYS:
            raise ValueError(
                f"{expected_player_id} Visual profile is stale for "
                f"{game_id}: {age_days} calendar days"
            )

    expected_status = classify_profile(source)
    if row.get("status") != expected_status:
        raise ValueError(
            f"Visual status mismatch for {expected_player_id}: "
            f"expected {expected_status}"
        )
    if expected_status == "raw_ready":
        _validate_profile_season(
            expected_player_id,
            source["season"],
            game_ids=game_ids,
            first_pitches=first_pitches,
        )
        _validate_raw_profile(expected_player_id, source)
    elif expected_status == "weighted_only":
        _validate_profile_season(
            expected_player_id,
            source["season"],
            game_ids=game_ids,
            first_pitches=first_pitches,
        )
        _validate_avg(
            source["pitch_avg"],
            label=f"{expected_player_id}.pitch_avg",
        )
        _validate_avg(
            source["velocity_avg"],
            label=f"{expected_player_id}.velocity_avg",
        )

    if verify_hash:
        expected_hash = canonical_json_hash(source)
        if row.get("content_hash") != expected_hash:
            raise ValueError(
            f"Visual content hash mismatch for {expected_player_id}"
        )


def _validate_profile_season(
    player_id,
    season,
    *,
    game_ids,
    first_pitches,
):
    expected_seasons = {
        first_pitches[game_id].year for game_id in game_ids
    }
    if len(expected_seasons) != 1:
        raise ValueError("Visual game scope crosses operation seasons")
    expected = next(iter(expected_seasons))
    if type(season) is not int or season != expected:
        raise ValueError(
            f"{player_id} Visual profile season must equal {expected}"
        )


def _validate_raw_profile(
    expected_player_id: str,
    profile: Mapping[str, Any],
) -> None:
    _validate_response_rows(
        profile["stuffStats"],
        label_key="stuff",
        opportunities_key="total",
        response_name="pitch",
        player_id=expected_player_id,
    )
    velocity_labels = _validate_response_rows(
        profile["velocityAvg"],
        label_key="label",
        opportunities_key="abs",
        response_name="velocity",
        player_id=expected_player_id,
    )
    if set(velocity_labels) != REQUIRED_VELOCITY_BANDS:
        raise ValueError(
            f"{expected_player_id} velocity responses must contain "
            "all required velocity bands"
        )


def _validate_response_rows(
    rows: list[Any],
    *,
    label_key: str,
    opportunities_key: str,
    response_name: str,
    player_id: str,
) -> tuple[str, ...]:
    seen: set[str] = set()
    labels = []
    for row in rows:
        if not isinstance(row, Mapping):
            raise ValueError(
                f"{player_id} {response_name} response must be an object"
            )
        label = row.get(label_key)
        if not isinstance(label, str) or not label.strip():
            raise ValueError(
                f"{player_id} {response_name} response label is invalid"
            )
        label = label.strip()
        if label in seen:
            duplicate = (
                "duplicate pitch label"
                if response_name == "pitch"
                else "duplicate velocity band"
            )
            raise ValueError(f"{player_id} has {duplicate}: {label}")
        _validate_avg(
            row.get("avg"),
            label=f"{player_id}.{response_name}.{label}.avg",
        )
        opportunities = row.get(opportunities_key)
        if type(opportunities) is not int or opportunities < 0:
            raise ValueError(
                f"{player_id}.{response_name}.{label} opportunities "
                "must be a nonnegative integer"
            )
        seen.add(label)
        labels.append(label)
    return tuple(labels)


def _validate_avg(value: Any, *, label: str) -> None:
    if (
        type(value) not in (int, float)
        or type(value) is bool
        or not math.isfinite(float(value))
    ):
        raise ValueError(f"{label} must be a finite AVG")
    if not 0 <= float(value) <= 1:
        raise ValueError(f"{label} must be between 0 and 1")


def _normalize_first_pitches(
    value: Mapping[str, datetime | str] | Any,
) -> dict[str, datetime]:
    if not isinstance(value, Mapping):
        raise TypeError("game_first_pitches must be a mapping")
    result = {}
    for game_id in sorted(value):
        _validate_game_id(game_id)
        result[game_id] = _aware_datetime(
            value[game_id],
            label=f"first pitch for {game_id}",
        )
    return result


def _normalize_player_game_ids(
    value: Mapping[str, Iterable[str]] | Any,
    *,
    known_game_ids: set[str],
) -> dict[str, tuple[str, ...]]:
    if not isinstance(value, Mapping):
        raise TypeError("player_game_ids must be a mapping")
    result = {}
    for player_id in sorted(value):
        _validate_player_id(player_id)
        result[player_id] = _game_id_tuple(
            value[player_id],
            label=f"{player_id}.game_ids",
            known_game_ids=known_game_ids,
        )
    return result


def _relationship_for(
    player_id: str,
    relationships: Mapping[str, tuple[str, ...]],
) -> tuple[str, ...]:
    game_ids = relationships.get(player_id)
    if not game_ids:
        raise ValueError(
            f"player-to-game relationship is required for {player_id}"
        )
    return game_ids


def _game_id_tuple(
    values: Iterable[str] | Any,
    *,
    label: str,
    known_game_ids: set[str],
) -> tuple[str, ...]:
    if isinstance(values, str) or not isinstance(values, Iterable):
        raise TypeError(f"{label} must be an iterable of game IDs")
    result = set()
    for game_id in values:
        _validate_game_id(game_id)
        if game_id not in known_game_ids:
            raise ValueError(f"{label} references unknown game ID: {game_id}")
        result.add(game_id)
    if not result:
        raise ValueError(f"{label} must contain at least one game ID")
    return tuple(sorted(result))


def _canonical_manifest_game_ids(
    values: Any,
    *,
    label: str,
    known_game_ids: set[str],
) -> tuple[str, ...]:
    if type(values) is not list:
        raise ValueError(f"{label} must be a canonical list")
    normalized = _game_id_tuple(
        values,
        label=label,
        known_game_ids=known_game_ids,
    )
    if values != list(normalized):
        raise ValueError(f"{label} must be sorted and unique")
    return normalized


def _validate_exclusion_row(
    player_id: str,
    row: Any,
    *,
    known_game_ids: set[str],
) -> None:
    if (
        not isinstance(row, Mapping)
        or set(row) != _APPROVED_EXCLUSION_FIELDS
    ):
        raise ValueError(
            f"approved exclusion for {player_id} has invalid fields"
        )
    _validate_json_document(
        row,
        label=f"approved exclusion for {player_id}",
    )
    if row.get("player_id") != player_id:
        raise ValueError(
            f"approved exclusion identity mismatch for {player_id}"
        )
    _validate_exclusion_reason(player_id, row.get("reason"))
    _canonical_manifest_game_ids(
        row.get("game_ids"),
        label=f"{player_id}.approved_exclusion.game_ids",
        known_game_ids=known_game_ids,
    )


def _aware_datetime(value: Any, *, label: str) -> datetime:
    if not isinstance(value, (datetime, str)):
        raise ValueError(f"{label} must be a valid ISO timestamp")
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError as error:
            raise ValueError(f"{label} must be a valid ISO timestamp") from error
    else:
        parsed = value
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{label} must be timezone-aware")
    return parsed


def _approved_exclusions(
    value: Mapping[str, Any] | Iterable[Mapping[str, Any]] | None,
    *,
    relationships: Mapping[str, tuple[str, ...]],
    known_game_ids: set[str],
) -> dict[str, dict[str, Any]]:
    if value is None:
        return {}
    if isinstance(value, Mapping):
        rows = value.items()
    else:
        rows = []
        for item in value:
            if not isinstance(item, Mapping):
                raise TypeError("approved exclusion must be a mapping")
            rows.append((None, item))

    result: dict[str, dict[str, Any]] = {}
    for keyed_player_id, row in rows:
        if (
            not isinstance(row, Mapping)
            or set(row) != _APPROVED_EXCLUSION_FIELDS
        ):
            player_label = keyed_player_id or "<unknown>"
            raise ValueError(
                f"approved exclusion for {player_label} has invalid fields"
            )
        _validate_json_document(row, label="approved exclusion")
        player_id = row.get("player_id")
        _validate_player_id(player_id)
        if keyed_player_id is not None and keyed_player_id != player_id:
            raise ValueError(
                f"approved exclusion identity mismatch for {keyed_player_id}"
            )
        reason = _validate_exclusion_reason(player_id, row.get("reason"))
        game_ids = _canonical_manifest_game_ids(
            row.get("game_ids"),
            label=f"{player_id}.approved_exclusion.game_ids",
            known_game_ids=known_game_ids,
        )
        if game_ids != _relationship_for(player_id, relationships):
            raise ValueError(
                f"Visual game relationship mismatch for {player_id}"
            )
        normalized = {
            "player_id": player_id,
            "reason": reason,
            "game_ids": list(game_ids),
        }
        if player_id in result and result[player_id] != normalized:
            raise ValueError(f"conflicting approved exclusions for {player_id}")
        result[player_id] = normalized
    return result


def _validate_exclusion_reason(player_id: str, reason: Any) -> str:
    if reason not in APPROVED_EXCLUSION_REASONS:
        raise ValueError(
            f"approved exclusion reason is invalid for {player_id}"
        )
    return reason


def _validate_json_document(value: Any, *, label: str) -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            if type(key) is not str:
                raise ValueError(f"{label} must use string mapping keys")
            _validate_json_document(item, label=f"{label}.{key}")
        return
    if type(value) is list:
        for index, item in enumerate(value):
            _validate_json_document(item, label=f"{label}[{index}]")
        return
    if value is None or type(value) in (str, bool, int):
        return
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError(f"{label} must be a finite JSON number")
        return
    raise ValueError(f"{label} contains an unsupported JSON value")


def _player_id_set(values: Iterable[str], *, label: str) -> set[str]:
    if isinstance(values, str) or not isinstance(values, Iterable):
        raise TypeError(f"{label} must be an iterable of player IDs")
    result = set(values)
    for player_id in result:
        _validate_player_id(player_id)
    return result


def _validate_player_id(player_id: Any) -> None:
    if not isinstance(player_id, str) or not player_id.strip():
        raise ValueError("player ID must be a non-empty string")


def _validate_game_id(game_id: Any) -> None:
    if not isinstance(game_id, str) or not game_id.strip():
        raise ValueError("game ID must be a non-empty string")


__all__ = [
    "APPROVED_EXCLUSION_REASONS",
    "MAX_SEASON_PROFILE_AGE_DAYS",
    "REQUIRED_VELOCITY_BANDS",
    "Readiness",
    "SourceWorkItem",
    "assess_visual_readiness",
    "build_visual_manifest",
    "build_visual_work_queue",
    "classify_profile",
]
