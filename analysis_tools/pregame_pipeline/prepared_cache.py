from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any


_SAFE_NAME = re.compile(r"^[a-z][a-z0-9-]{0,63}$")
_MAX_JSON_BYTES = 16 * 1024 * 1024

PREPARED_NAMES = (
    "source-index",
    "player-index",
    "starter-index",
    "bullpen-index",
    "market",
    "expected-lineups",
    "expected-response",
    "timing",
)


@dataclass(frozen=True)
class PreparedArtifact:
    path: Path
    content_hash: str
    payload: dict[str, Any]


def canonical_json_bytes(value: Any) -> bytes:
    return (
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        + "\n"
    ).encode("utf-8")


class PreparedCache:
    def __init__(self, root: Path):
        self.root = root

    def path_for(self, game_date: date, name: str) -> Path:
        if not _SAFE_NAME.fullmatch(name):
            raise ValueError("unsafe prepared cache name")
        return self.root / game_date.isoformat() / "prepared" / f"{name}.json"

    def write(
        self, game_date: date, name: str, payload: dict[str, Any]
    ) -> PreparedArtifact:
        path = self.path_for(game_date, name)
        data = canonical_json_bytes(payload)
        digest = "sha256:" + hashlib.sha256(data).hexdigest()
        envelope = canonical_json_bytes({
            "schema_version": "pregame-prepared.v1",
            "content_hash": digest,
            "payload": payload,
        })
        atomic_replace(path, envelope)
        return PreparedArtifact(path, digest, payload)

    def read(self, game_date: date, name: str) -> PreparedArtifact:
        path = self.path_for(game_date, name)
        envelope = read_strict_json(path, label="prepared cache")
        if envelope.get("schema_version") != "pregame-prepared.v1":
            raise ValueError("prepared cache schema mismatch")
        payload = envelope.get("payload")
        if not isinstance(payload, dict):
            raise ValueError("prepared cache payload must be an object")
        digest = "sha256:" + hashlib.sha256(
            canonical_json_bytes(payload)
        ).hexdigest()
        if digest != envelope.get("content_hash"):
            raise ValueError("prepared cache hash mismatch")
        return PreparedArtifact(path, digest, payload)


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def atomic_replace(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
        temp = Path(handle.name)
    os.replace(temp, path)
    directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def read_strict_json(path: Path, *, label="JSON cache") -> dict[str, Any]:
    if path.stat().st_size > _MAX_JSON_BYTES:
        raise ValueError(f"{label} exceeds size limit")
    payload = json.loads(
        path.read_text(encoding="utf-8"), object_pairs_hook=_unique_object
    )
    if not isinstance(payload, dict):
        raise ValueError(f"{label} root must be an object")
    return payload


def build_prepared_state(cache, game_date, payloads):
    missing = set(PREPARED_NAMES) - set(payloads)
    extra = set(payloads) - set(PREPARED_NAMES)
    if missing or extra:
        raise ValueError(
            f"prepared payload set mismatch: missing={sorted(missing)} extra={sorted(extra)}"
        )
    return {
        name: cache.write(game_date, name, payloads[name]).content_hash
        for name in PREPARED_NAMES
    }
