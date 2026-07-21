"""Strict loading and content verification for V2 live source manifests."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import hashlib
import json
import math
from pathlib import Path, PureWindowsPath
import re
from types import MappingProxyType
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator


_KST_OFFSET = timedelta(hours=9)
_SHA256 = re.compile(r"^sha256:[0-9a-f]{64}$")
_FINAL_SNAPSHOT_KIND = "final_snapshot"
_MAX_MATERIALIZATION_DEPTH = 64


class LiveSourceError(ValueError):
    """Raised when a live source manifest or payload cannot be trusted."""


class _MaterializationError(Exception):
    """Raised only when an external Mapping cannot be safely read."""


_MAPPING_ACCESS_ERRORS = (LookupError, RuntimeError, TypeError, ValueError)


def _mapping_items(value: Mapping[Any, Any]) -> tuple[tuple[Any, Any], ...]:
    try:
        keys = tuple(value)
    except _MAPPING_ACCESS_ERRORS as error:
        raise _MaterializationError("mapping iteration failed") from error

    validated_keys = []
    seen = set()
    for key in keys:
        if type(key) is not str:
            raise _MaterializationError(
                "mapping keys must be exact strings"
            )
        if key in seen:
            raise _MaterializationError("mapping contains duplicate key")
        seen.add(key)
        validated_keys.append(key)

    items = []
    for key in validated_keys:
        try:
            item = value[key]
        except _MAPPING_ACCESS_ERRORS as error:
            raise _MaterializationError("mapping item access failed") from error
        items.append((key, item))
    return tuple(items)


class LiveSourceReference(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    source_id: str = Field(min_length=1)
    kind: str = Field(min_length=1)
    path: str = Field(min_length=1)
    sha256: str
    captured_at: datetime
    game_id: str | None = None

    @field_validator("sha256")
    @classmethod
    def sha256_is_lowercase(cls, value: str) -> str:
        return _lowercase_sha256(value, "sha256")

    @field_validator("captured_at")
    @classmethod
    def captured_at_is_kst(cls, value: datetime) -> datetime:
        return _kst_datetime(value, "captured_at")


class FittedArtifactContract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    feature_schema_hash: str
    parameter_hash: str
    fitted_artifact_hash: str

    @field_validator(
        "feature_schema_hash", "parameter_hash", "fitted_artifact_hash"
    )
    @classmethod
    def hashes_are_lowercase(cls, value: str, info) -> str:
        return _lowercase_sha256(value, info.field_name)


class LiveSourceManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["live-source-manifest.v1"]
    game_date: date
    generated_at: datetime
    phase: Literal["FINAL"]
    final_snapshot_source_id: str = Field(min_length=1)
    fitted_contract: FittedArtifactContract
    sources: tuple[LiveSourceReference, ...]

    @field_validator("generated_at")
    @classmethod
    def generated_at_is_kst(cls, value: datetime) -> datetime:
        return _kst_datetime(value, "generated_at")


@dataclass(frozen=True)
class LiveSourceBundle:
    manifest: LiveSourceManifest
    repository_root: Path
    references: Mapping[str, LiveSourceReference]
    payloads: Mapping[str, Mapping[str, Any]]

    def __post_init__(self):
        try:
            frozen_references = MappingProxyType(
                dict(_mapping_items(self.references))
            )
            frozen_payloads = MappingProxyType(
                {
                    source_id: _freeze_json(payload)
                    for source_id, payload in _mapping_items(self.payloads)
                }
            )
        except _MaterializationError as error:
            raise LiveSourceError(
                f"could not materialize live source bundle: {error}"
            ) from error
        object.__setattr__(self, "references", frozen_references)
        object.__setattr__(self, "payloads", frozen_payloads)

    @property
    def phase(self) -> Literal["FINAL"]:
        return self.manifest.phase

    def reference(self, source_id: str) -> LiveSourceReference:
        source_id = _exact_source_id(source_id)
        try:
            return self.references[source_id]
        except (KeyError, TypeError) as error:
            raise LiveSourceError(f"unknown source_id: {source_id!r}") from error
        except (RuntimeError, ValueError) as error:
            raise _MaterializationError(
                "source reference access failed"
            ) from error

    def payload(self, source_id: str) -> dict[str, Any]:
        source_id = _exact_source_id(source_id)
        try:
            retained = self.payloads[source_id]
        except (KeyError, TypeError) as error:
            raise LiveSourceError(f"unknown source_id: {source_id!r}") from error
        except (RuntimeError, ValueError) as error:
            raise _MaterializationError(
                "source payload access failed"
            ) from error
        copied = _thaw_json(retained)
        if not isinstance(copied, dict):  # Guard construction outside the loader.
            raise LiveSourceError(f"payload for source_id {source_id!r} is invalid")
        return copied


def _exact_source_id(value: object) -> str:
    if type(value) is not str:
        raise LiveSourceError("source_id must be an exact str")
    return value


def load_live_source_manifest(
    path: str | Path, repository_root: str | Path
) -> LiveSourceBundle:
    """Load a live source manifest and verify each referenced payload."""

    manifest_path = _path(path, "manifest path")
    manifest_bytes = _read_bytes(manifest_path, "live source manifest")
    return load_live_source_manifest_bytes(manifest_bytes, repository_root)


def load_live_source_manifest_bytes(
    manifest_bytes: bytes, repository_root: str | Path
) -> LiveSourceBundle:
    """Load a live bundle from one immutable manifest byte snapshot."""
    if type(manifest_bytes) is not bytes:
        raise LiveSourceError("live source manifest snapshot must be bytes")
    return _load_live_source_manifest_bytes(manifest_bytes, repository_root)


def _load_live_source_manifest_bytes(
    manifest_bytes: bytes, repository_root: str | Path
) -> LiveSourceBundle:
    root = _repository_root(repository_root)
    manifest_payload = _parse_json(manifest_bytes, "live source manifest")
    try:
        manifest = LiveSourceManifest.model_validate(
            manifest_payload, strict=False
        )
    except ValidationError as error:
        raise LiveSourceError(f"invalid live source manifest: {error}") from error

    references: dict[str, LiveSourceReference] = {}
    for reference in manifest.sources:
        if reference.source_id in references:
            raise LiveSourceError(
                f"duplicate source_id in live source manifest: {reference.source_id!r}"
            )
        references[reference.source_id] = reference

    try:
        final_reference = references[manifest.final_snapshot_source_id]
    except KeyError as error:
        raise LiveSourceError(
            "final snapshot source_id does not reference a manifest source"
        ) from error
    if final_reference.kind != _FINAL_SNAPSHOT_KIND:
        raise LiveSourceError(
            "final snapshot source must have kind "
            f"{_FINAL_SNAPSHOT_KIND!r}"
        )

    payloads: dict[str, Mapping[str, Any]] = {}
    for reference in manifest.sources:
        source_path = _resolve_source_path(reference.path, root)
        source_bytes = _read_bytes(
            source_path, f"source payload {reference.path!r}"
        )
        actual_hash = "sha256:" + hashlib.sha256(source_bytes).hexdigest()
        if actual_hash != reference.sha256:
            raise LiveSourceError(
                f"hash mismatch for source_id {reference.source_id!r}"
            )
        payload = _parse_json(
            source_bytes, f"source payload {reference.path!r}"
        )
        if not isinstance(payload, dict):
            raise LiveSourceError(
                f"source payload {reference.path!r} must be a JSON object"
            )
        payloads[reference.source_id] = payload

    return LiveSourceBundle(
        manifest=manifest,
        repository_root=root,
        references=references,
        payloads=payloads,
    )


def _lowercase_sha256(value: str, field_name: str) -> str:
    if _SHA256.fullmatch(value) is None:
        raise ValueError(f"{field_name} must be a lowercase sha256 hash")
    return value


def _kst_datetime(value: datetime, field_name: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() != _KST_OFFSET:
        raise ValueError(f"{field_name} must be timezone-aware KST (+09:00)")
    return value


def _repository_root(value: str | Path) -> Path:
    root = _path(value, "repository root")
    try:
        resolved = root.resolve(strict=True)
    except (OSError, RuntimeError) as error:
        raise LiveSourceError("repository root cannot be resolved") from error
    if not resolved.is_dir():
        raise LiveSourceError("repository root must be a directory")
    return resolved


def _path(value: str | Path, name: str) -> Path:
    try:
        return Path(value)
    except (TypeError, ValueError) as error:
        raise LiveSourceError(f"{name} must be path-like") from error


def _resolve_source_path(source_path: str, repository_root: Path) -> Path:
    relative = Path(source_path)
    if relative.is_absolute() or PureWindowsPath(source_path).is_absolute():
        raise LiveSourceError(f"absolute source path is not allowed: {source_path!r}")
    try:
        resolved = (repository_root / relative).resolve(strict=True)
    except (OSError, RuntimeError) as error:
        raise LiveSourceError(
            f"source path cannot be resolved: {source_path!r}"
        ) from error
    if not resolved.is_relative_to(repository_root):
        raise LiveSourceError(
            f"source path is outside repository root: {source_path!r}"
        )
    return resolved


def _read_bytes(path: Path, description: str) -> bytes:
    try:
        return path.read_bytes()
    except OSError as error:
        raise LiveSourceError(f"cannot read {description}") from error


def _parse_json(value: bytes, description: str) -> Any:
    def reject_constant(constant: str):
        raise LiveSourceError(
            f"non-finite JSON number in {description}: {constant}"
        )

    def finite_float(number: str) -> float:
        parsed = float(number)
        if not math.isfinite(parsed):
            raise LiveSourceError(
                f"non-finite JSON number in {description}: {number}"
            )
        return parsed

    def without_duplicate_keys(pairs):
        result = {}
        for key, item in pairs:
            if key in result:
                raise LiveSourceError(
                    f"duplicate JSON key in {description}: {key!r}"
                )
            result[key] = item
        return result

    try:
        return json.loads(
            value,
            parse_constant=reject_constant,
            parse_float=finite_float,
            object_pairs_hook=without_duplicate_keys,
        )
    except LiveSourceError:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise LiveSourceError(f"invalid JSON in {description}") from error


def _freeze_json(value: Any) -> Any:
    return _walk_materialized_value(value, mode="freeze", active=set(), depth=0)


def _thaw_json(value: Any) -> Any:
    return _walk_materialized_value(value, mode="thaw", active=set(), depth=0)


def _materialize_live_value(value: Any) -> Any:
    return _walk_materialized_value(
        value, mode="materialize", active=set(), depth=0
    )


def _walk_materialized_value(
    value: Any, *, mode: str, active: set[int], depth: int
) -> Any:
    is_mapping = isinstance(value, Mapping)
    is_sequence = (
        isinstance(value, Sequence)
        and not isinstance(value, (str, bytes, bytearray))
        and (mode == "materialize" or isinstance(value, (list, tuple)))
    )
    if not is_mapping and not is_sequence:
        return value
    if depth >= _MAX_MATERIALIZATION_DEPTH:
        raise _MaterializationError(
            "live input nesting depth exceeds 64"
        )
    identity = id(value)
    if identity in active:
        raise _MaterializationError("cyclic live input structure")
    active.add(identity)
    try:
        if is_mapping:
            materialized = {
                key: _walk_materialized_value(
                    item,
                    mode=mode,
                    active=active,
                    depth=depth + 1,
                )
                for key, item in _mapping_items(value)
            }
            if mode == "freeze":
                return MappingProxyType(materialized)
            return materialized
        materialized = [
            _walk_materialized_value(
                item,
                mode=mode,
                active=active,
                depth=depth + 1,
            )
            for item in value
        ]
        return tuple(materialized) if mode == "freeze" else materialized
    finally:
        active.remove(identity)
