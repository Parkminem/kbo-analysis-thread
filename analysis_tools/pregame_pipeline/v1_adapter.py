"""Read only, validate, and bind existing V1 captures to a frozen bundle."""

from __future__ import annotations

from dataclasses import dataclass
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


def load_v1_root(root, *, game_ids, frozen_input_hash):
    root = Path(root).resolve(strict=True)
    available = []
    missing = []
    for game_id in game_ids:
        path = _single_v1_candidate(root, game_id)
        if path is None:
            missing.append(game_id)
            continue
        payload = read_strict_json(path)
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
