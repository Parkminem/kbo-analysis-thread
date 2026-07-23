"""Read only, validate, and bind existing V1 captures to a frozen bundle."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from analysis_tools.model_v2.v1_shadow import (
    V1_CAPTURE_SCHEMA_VERSION,
    ShadowValidationError,
    validate_v1_for_comparison,
)

from .prepared_cache import read_strict_json


@dataclass(frozen=True)
class V1InputSet:
    root: Path
    available_game_ids: tuple[str, ...]
    missing_game_ids: tuple[str, ...]
    status: str


def validate_v1_binding(
    payload,
    *,
    game_identity,
    frozen_input_hash,
):
    """Validate one V1 capture against its canonical frozen-game binding."""

    if not isinstance(payload, Mapping):
        raise ShadowValidationError(
            "V1 comparison artifact must be an object"
        )
    if payload.get("schema_version") not in {
        "v1-shadow-input.v1",
        V1_CAPTURE_SCHEMA_VERSION,
    }:
        raise ShadowValidationError(
            "V1 comparison schema version is unsupported"
        )
    identity = _canonical_binding(game_identity)
    validated = validate_v1_for_comparison(payload)
    game_id = identity["game_id"]
    if validated["game_id"] != game_id:
        raise ValueError(f"{game_id}: V1 game ID mismatch")
    if (
        validated["scheduled_first_pitch"]
        != identity["scheduled_first_pitch"]
    ):
        raise ValueError(
            f"{game_id}: V1 scheduled first pitch mismatch"
        )
    if validated["narrative"]["source_hash"] != frozen_input_hash:
        raise ValueError(f"{game_id}: frozen input hash mismatch")
    ordered_team_ids = (
        validated.get("away_team_id"),
        validated.get("home_team_id"),
    )
    if any(
        not isinstance(team_id, str) or not team_id.strip()
        for team_id in ordered_team_ids
    ):
        raise ValueError(f"{game_id}: ordered team identity is required")
    if ordered_team_ids != (
        identity["away_team_id"],
        identity["home_team_id"],
    ):
        raise ValueError(f"{game_id}: ordered team identity mismatch")
    _validate_team_identity(validated, identity)
    return validated


def load_v1_root(
    root,
    *,
    game_ids,
    frozen_input_hash,
    game_identities=(),
):
    root = Path(root).resolve(strict=True)
    identities = {
        binding["game_id"]: identity
        for identity in game_identities
        for binding in (_canonical_binding(identity),)
    }
    if identities and set(identities) != set(game_ids):
        raise ValueError("V1 canonical game identities do not match game IDs")
    available = []
    missing = []
    for game_id in game_ids:
        path = _single_v1_candidate(root, game_id)
        if path is None:
            missing.append(game_id)
            continue
        payload = read_strict_json(path)
        identity = identities.get(game_id)
        if identity is not None:
            validate_v1_binding(
                payload,
                game_identity=identity,
                frozen_input_hash=frozen_input_hash,
            )
        else:
            if payload.get("schema_version") not in {
                "v1-shadow-input.v1",
                V1_CAPTURE_SCHEMA_VERSION,
            }:
                raise ShadowValidationError(
                    "V1 comparison schema version is unsupported"
                )
            payload = validate_v1_for_comparison(payload)
            if payload["game_id"] != game_id:
                raise ValueError(f"{game_id}: V1 game ID mismatch")
            if payload["narrative"]["source_hash"] != frozen_input_hash:
                raise ValueError(f"{game_id}: frozen input hash mismatch")
        available.append(game_id)
    return V1InputSet(
        root,
        tuple(available),
        tuple(missing),
        "v1_input_required" if missing else "complete",
    )


def _single_v1_candidate(root, game_id):
    root = Path(root).resolve(strict=True)
    candidates = [root / f"{game_id}.json", *root.glob(f"*/{game_id}.json")]
    existing = []
    for candidate in candidates:
        if not candidate.exists():
            continue
        resolved = candidate.resolve(strict=True)
        if not resolved.is_relative_to(root) or not resolved.is_file():
            raise ValueError("V1 input escapes V1 root")
        existing.append(resolved)
    unique = tuple(dict.fromkeys(existing))
    if len(unique) > 1:
        raise ValueError(f"multiple V1 inputs exist: {game_id}")
    return unique[0] if unique else None


def _canonical_binding(game_identity):
    if isinstance(game_identity, Mapping):
        game_id = game_identity.get("game_id")
        first_pitch = game_identity.get("scheduled_first_pitch")
        away_team_id = game_identity.get("away_team_id")
        home_team_id = game_identity.get("home_team_id")
    else:
        game_id = getattr(game_identity, "game_id", None)
        first_pitch = getattr(
            game_identity, "scheduled_first_pitch", None
        )
        away = getattr(game_identity, "away", None)
        home = getattr(game_identity, "home", None)
        away_team_id = getattr(away, "team_id", None)
        home_team_id = getattr(home, "team_id", None)
    if isinstance(first_pitch, datetime):
        first_pitch = first_pitch.isoformat()
    values = {
        "game_id": game_id,
        "scheduled_first_pitch": first_pitch,
        "away_team_id": away_team_id,
        "home_team_id": home_team_id,
    }
    if any(
        not isinstance(value, str) or not value.strip()
        for value in values.values()
    ):
        raise ValueError("canonical V1 game identity is incomplete")
    return values


def _validate_team_identity(payload, identity):
    categorical = payload.get("categorical", payload)
    if not isinstance(categorical, Mapping):
        raise ValueError("V1 categorical selections must be an object")
    selections = [
        categorical[key]
        for key in ("side", "first_five", "handicap_side")
        if key in categorical
    ]
    for key in ("run_line", "handicap"):
        value = categorical.get(key)
        if isinstance(value, Mapping):
            selections.append(
                value.get("team_id", value.get("selection"))
            )
    allowed = {
        "home",
        "away",
        identity["home_team_id"].casefold(),
        identity["away_team_id"].casefold(),
    }
    for selection in selections:
        if not isinstance(selection, str):
            raise ValueError("V1 team selection is invalid")
        cleaned = selection.strip()
        for suffix in ("5이닝 승", "승", " win"):
            if cleaned.casefold().endswith(suffix.casefold()):
                cleaned = cleaned[: -len(suffix)].strip()
        if cleaned.casefold() not in allowed:
            raise ValueError("V1 team identity mismatch")
