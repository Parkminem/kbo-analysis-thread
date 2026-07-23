"""Immutable V1 shadow captures and prospective enrollment contracts."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import stat
from typing import Any


KST = timezone(timedelta(hours=9))
SHADOW_START_SCHEMA_VERSION = "shadow-start.v1"
V1_CAPTURE_SCHEMA_VERSION = "v1-shadow-artifact.v1"
ENROLLMENT_SCHEMA_VERSION = "shadow-enrollment.v1"
_COMMIT = re.compile(r"^[0-9a-f]{40}$")
_HASH = re.compile(r"^sha256:[0-9a-f]{64}$")
_NUMERIC_FIELDS = ("win_probability", "starter_ip", "run_interval", "score")
_FRESHNESS_FIELDS = frozenset({"captured_at", "generated_at", "stored_at"})
_EPOCH_PINS = (
    "implementation_commit",
    "config_hash",
    "feature_schema_hash",
    "fitted_artifact_revision",
    "parameter_hash",
)
_ENROLLMENT_FIELDS = {
    "schema_version",
    "game_id",
    "shadow_start",
    "scheduled_first_pitch",
    "threshold_snapshot_hash",
    "v1_artifact_hash",
    "v2_artifact_hash",
    "v1_store_revision",
    "v2_store_revision",
    "v1_stored_at",
    "v2_stored_at",
    "stored_at",
    "epoch_pins",
}


class ShadowValidationError(ValueError):
    """A shadow artifact or enrollment violates an immutable contract."""


def _canonical_bytes(value: Any) -> bytes:
    _validate_finite_json(value, "canonical JSON")

    def mapping_default(item: Any) -> dict[str, Any]:
        if isinstance(item, Mapping):
            return dict(item)
        raise TypeError(f"{type(item).__name__} is not JSON serializable")

    try:
        return (
            json.dumps(
                value,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
                default=mapping_default,
            )
            + "\n"
        ).encode("utf-8")
    except (TypeError, ValueError, OverflowError) as error:
        raise ShadowValidationError(
            "canonical JSON is not serializable"
        ) from error


def canonical_json_hash(value: Any) -> str:
    """Return the repository's content-addressed JSON hash."""

    return "sha256:" + hashlib.sha256(_canonical_bytes(value)).hexdigest()


def _mapping(value: Any, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ShadowValidationError(f"{label} must be an object")
    return value


def _text(value: Any, label: str) -> str:
    if type(value) is not str or not value:
        raise ShadowValidationError(f"{label} must be a non-empty string")
    return value


def _hash(value: Any, label: str) -> str:
    if type(value) is not str or not _HASH.fullmatch(value):
        raise ShadowValidationError(f"{label} must be a SHA-256 value")
    return value


def _commit(value: Any, label: str) -> str:
    if type(value) is not str or not _COMMIT.fullmatch(value):
        raise ShadowValidationError(f"{label} must be a full Git commit")
    return value


def _kst(value: Any, label: str) -> datetime:
    if type(value) is not str:
        raise ShadowValidationError(f"{label} must be a KST timestamp")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as error:
        raise ShadowValidationError(f"{label} must be a KST timestamp") from error
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(hours=9):
        raise ShadowValidationError(f"{label} must be a KST timestamp")
    return parsed


def _load_json(value: str | Path | Mapping[str, Any], label: str) -> dict[str, Any]:
    if isinstance(value, Mapping):
        loaded = deepcopy(dict(value))
        _validate_finite_json(loaded, label)
        return loaded
    try:
        raw = Path(value).read_bytes()
    except (OSError, TypeError, ValueError) as error:
        raise ShadowValidationError(f"cannot read {label}: {value}") from error
    loaded = _strict_json_bytes(raw, label)
    if not isinstance(loaded, dict):
        raise ShadowValidationError(f"{label} must contain an object")
    return loaded


def _strict_json_bytes(value: bytes, label: str) -> Any:
    def reject_constant(constant: str):
        raise ShadowValidationError(
            f"non-finite JSON number in {label}: {constant}"
        )

    def finite_float(number: str) -> float:
        parsed = float(number)
        if not math.isfinite(parsed):
            reject_constant(number)
        return parsed

    def without_duplicate_keys(pairs):
        result = {}
        for key, item in pairs:
            if key in result:
                raise ShadowValidationError(
                    f"duplicate JSON key in {label}: {key}"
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
    except ShadowValidationError:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ShadowValidationError(f"invalid JSON in {label}") from error


def _artifact_store(artifact: Mapping[str, Any], label: str) -> Mapping[str, Any]:
    value = artifact.get("artifact_store")
    if value is None:
        value = {
            "revision": artifact.get("artifact_store_revision"),
            "stored_at": artifact.get("stored_at"),
        }
    store = _mapping(value, f"{label}.artifact_store")
    _hash(store.get("revision"), f"{label}.artifact_store.revision")
    _kst(store.get("stored_at"), f"{label}.artifact_store.stored_at")
    return store


def _artifact_hash(artifact: Mapping[str, Any], label: str) -> str:
    stored = artifact.get("artifact_hash")
    if stored is None:
        raise ShadowValidationError(f"{label}.artifact_hash is required")
    _hash(stored, f"{label}.artifact_hash")
    unsigned = dict(artifact)
    unsigned.pop("artifact_hash", None)
    expected = canonical_json_hash(unsigned)
    if stored != expected:
        raise ShadowValidationError(f"{label}.artifact_hash does not match its bytes")
    return stored


def validate_shadow_start(value: str | Path | Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        return load_shadow_start(value)
    return _validate_shadow_start_payload(_load_json(value, "shadow start"))


def _validate_shadow_start_payload(payload: dict[str, Any]) -> dict[str, Any]:
    required = {
        "schema_version",
        "shadow_start",
        "created_at",
        "implementation_commit",
        "config_hash",
        "feature_schema_hash",
        "fitted_artifact_revision",
        "parameter_hash",
        "v1_freeze_hash",
        "artifact_store_revision",
    }
    if set(payload) != required:
        missing = sorted(required - set(payload))
        extra = sorted(set(payload) - required)
        raise ShadowValidationError(
            f"shadow start fields mismatch; missing={missing}, extra={extra}"
        )
    if payload["schema_version"] != SHADOW_START_SCHEMA_VERSION:
        raise ShadowValidationError("shadow start schema version is unsupported")
    shadow_start = _kst(payload["shadow_start"], "shadow_start")
    created_at = _kst(payload["created_at"], "created_at")
    if created_at > shadow_start:
        raise ShadowValidationError("created_at cannot be after shadow_start")
    _commit(payload["implementation_commit"], "implementation_commit")
    for key in required - {"schema_version", "shadow_start", "created_at", "implementation_commit"}:
        _hash(payload[key], key)
    return payload


def load_shadow_start(
    path: str | Path, *, root_fd: int | None = None
) -> dict[str, Any]:
    target = Path(path)
    directory_fd = _ledger_directory(
        target,
        create=False,
        root_fd=root_fd,
        label="shadow root",
    )
    descriptor = None
    try:
        descriptor = _open_regular_file(
            target,
            directory_fd,
            os.O_RDONLY,
            "shadow start",
        )
        payload = _strict_json_bytes(_read_fd(descriptor), "shadow start")
        if not isinstance(payload, dict):
            raise ShadowValidationError("shadow start must contain an object")
        return _validate_shadow_start_payload(payload)
    finally:
        if descriptor is not None:
            os.close(descriptor)
        os.close(directory_fd)


def write_shadow_start(
    path: str | Path,
    value: Mapping[str, Any],
    *,
    root_fd: int | None = None,
) -> Path:
    payload = validate_shadow_start(value)
    target = Path(path)
    return _write_immutable_file(
        target,
        _canonical_bytes(payload),
        root_fd=root_fd,
        label="shadow start",
    )


def _validate_time_window(
    artifact: Mapping[str, Any],
    shadow_start: Mapping[str, Any],
    *,
    label: str,
) -> tuple[datetime, datetime, Mapping[str, Any]]:
    first_pitch = _kst(artifact.get("scheduled_first_pitch"), f"{label}.scheduled_first_pitch")
    generated_at = _kst(artifact.get("generated_at"), f"{label}.generated_at")
    store = _artifact_store(artifact, label)
    stored_at = _kst(store["stored_at"], f"{label}.artifact_store.stored_at")
    start = _kst(shadow_start["shadow_start"], "shadow_start")
    if generated_at >= first_pitch or stored_at >= first_pitch:
        raise ShadowValidationError(f"{label} was generated at or after first pitch")
    if stored_at < start:
        raise ShadowValidationError(f"{label} predates shadow start")
    if generated_at < start:
        raise ShadowValidationError(f"{label} is retrospective relative to shadow start")
    if generated_at > stored_at:
        raise ShadowValidationError(f"{label}.generated_at is after immutable store time")
    return first_pitch, stored_at, store


def _validate_v1_source_claims(payload: Mapping[str, Any]) -> None:
    categorical = _mapping(payload.get("categorical"), "categorical")
    if "run_line" in categorical:
        line = _mapping(categorical["run_line"], "categorical.run_line").get("line")
        if type(line) not in (int, float) or float(line) not in {-1.5, 1.5}:
            raise ShadowValidationError("V1 run line must be exactly +/-1.5")
    narrative = _mapping(payload.get("narrative"), "narrative")
    _text(narrative.get("text"), "narrative.text")
    claims = narrative.get("source_claims")
    if not isinstance(claims, list) or not all(type(item) is str for item in claims):
        raise ShadowValidationError("narrative.source_claims must be a string list")
    _hash(narrative.get("source_hash"), "narrative.source_hash")


def capture_v1_artifact(
    value: str | Path | Mapping[str, Any],
    shadow_start: str | Path | Mapping[str, Any],
) -> dict[str, Any]:
    """Capture only the categorical and narrative fields emitted by V1."""

    source = _load_json(value, "V1 input")
    epoch = validate_shadow_start(shadow_start)
    if source.get("schema_version") != "v1-shadow-input.v1":
        raise ShadowValidationError("V1 input schema version is unsupported")
    game_id = _text(source.get("game_id"), "game_id")
    away_team_id = _text(source.get("away_team_id"), "away_team_id")
    home_team_id = _text(source.get("home_team_id"), "home_team_id")
    first_pitch, stored_at, store = _validate_time_window(source, epoch, label="V1 input")
    generated_at = _kst(source["generated_at"], "V1 input.generated_at")
    if generated_at < _kst(epoch["shadow_start"], "shadow_start"):
        raise ShadowValidationError("V1 input is retrospective relative to shadow start")
    if _hash(source.get("v1_freeze_hash"), "v1_freeze_hash") != epoch["v1_freeze_hash"]:
        raise ShadowValidationError("v1_freeze_hash does not match shadow epoch")
    _hash(source.get("threshold_snapshot_hash"), "threshold_snapshot_hash")
    _validate_v1_source_claims(source)

    numeric_source = source.get("numeric", {})
    if not isinstance(numeric_source, Mapping):
        raise ShadowValidationError("numeric must be an object")
    artifact = {
        "schema_version": V1_CAPTURE_SCHEMA_VERSION,
        "game_id": game_id,
        "away_team_id": away_team_id,
        "home_team_id": home_team_id,
        "scheduled_first_pitch": first_pitch.isoformat(),
        "generated_at": generated_at.isoformat(),
        "artifact_store": {
            "revision": store["revision"],
            "stored_at": stored_at.isoformat(),
        },
        "v1_freeze_hash": source["v1_freeze_hash"],
        "threshold_snapshot_hash": source["threshold_snapshot_hash"],
        "categorical": deepcopy(source["categorical"]),
        "numeric": {key: numeric_source.get(key) for key in _NUMERIC_FIELDS},
        "narrative": deepcopy(source["narrative"]),
    }
    artifact = _strict_json_bytes(
        _canonical_bytes(artifact),
        "V1 capture artifact",
    )
    artifact["artifact_hash"] = canonical_json_hash(artifact)
    return artifact


def validate_v1_for_comparison(value: Mapping[str, Any]) -> dict[str, Any]:
    """Validate a V1 input or capture for pregame comparison without writing."""

    source = _load_json(value, "V1 comparison artifact")
    _validate_finite_json(source, "V1 comparison artifact")
    schema = source.get("schema_version")
    if schema not in {"v1-shadow-input.v1", V1_CAPTURE_SCHEMA_VERSION}:
        raise ShadowValidationError("V1 comparison schema version is unsupported")
    _text(source.get("game_id"), "V1 comparison.game_id")
    first_pitch = _kst(
        source.get("scheduled_first_pitch"),
        "V1 comparison.scheduled_first_pitch",
    )
    _validate_freshness_times(source, first_pitch, "V1 comparison")
    generated_at = _kst(
        source.get("generated_at"), "V1 comparison.generated_at"
    )
    store = _artifact_store(source, "V1 comparison")
    stored_at = _kst(
        store.get("stored_at"), "V1 comparison.artifact_store.stored_at"
    )
    if generated_at >= first_pitch or stored_at >= first_pitch:
        raise ShadowValidationError(
            "V1 comparison was generated or stored at or after first pitch"
        )
    if generated_at > stored_at:
        raise ShadowValidationError(
            "V1 comparison generated_at is after immutable store time"
        )
    _hash(source.get("v1_freeze_hash"), "V1 comparison.v1_freeze_hash")
    _hash(
        source.get("threshold_snapshot_hash"),
        "V1 comparison.threshold_snapshot_hash",
    )
    _validate_v1_source_claims(source)
    numeric = source.get("numeric", {})
    if not isinstance(numeric, Mapping):
        raise ShadowValidationError("V1 comparison.numeric must be an object")
    if schema == V1_CAPTURE_SCHEMA_VERSION:
        _artifact_hash(source, "V1 comparison")
    return source


def _validate_freshness_times(
    value: Any, first_pitch: datetime, label: str
) -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            child_label = f"{label}.{key}"
            if key in _FRESHNESS_FIELDS:
                if _kst(item, child_label) >= first_pitch:
                    raise ShadowValidationError(
                        f"{child_label} must be strictly before first pitch"
                    )
            else:
                _validate_freshness_times(item, first_pitch, child_label)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _validate_freshness_times(item, first_pitch, f"{label}[{index}]")


def _validate_finite_json(value: Any, label: str) -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            if type(key) is not str:
                raise ShadowValidationError(f"{label} keys must be strings")
            _validate_finite_json(item, label)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _validate_finite_json(item, label)
    elif isinstance(value, float) and not math.isfinite(value):
        raise ShadowValidationError(f"{label} numbers must be finite")


def write_v1_capture(
    path: str | Path,
    artifact: Mapping[str, Any],
    *,
    root_fd: int | None = None,
) -> Path:
    payload = dict(artifact)
    if payload.get("schema_version") == "v1-shadow-input.v1":
        raise ShadowValidationError("write_v1_capture expects a captured V1 artifact")
    if payload.get("schema_version") != V1_CAPTURE_SCHEMA_VERSION:
        raise ShadowValidationError("V1 capture schema version is unsupported")
    _text(payload.get("game_id"), "V1 artifact.game_id")
    _validate_time_window(payload, {
        "shadow_start": payload["generated_at"],
    }, label="V1 artifact")
    _artifact_hash(payload, "V1 artifact")
    _hash(payload.get("v1_freeze_hash"), "V1 artifact.v1_freeze_hash")
    _hash(payload.get("threshold_snapshot_hash"), "V1 artifact.threshold_snapshot_hash")
    _validate_v1_source_claims(payload)
    target = Path(path)
    return _write_immutable_file(
        target,
        _canonical_bytes(payload),
        root_fd=root_fd,
        label="V1 capture",
    )


def validate_v2_epoch(
    v1: Mapping[str, Any],
    v2: Mapping[str, Any],
    shadow_start: str | Path | Mapping[str, Any],
) -> None:
    epoch = validate_shadow_start(shadow_start)
    if v1.get("schema_version") != V1_CAPTURE_SCHEMA_VERSION:
        raise ShadowValidationError("V1 artifact schema version is unsupported")
    _artifact_hash(v1, "V1 artifact")
    first_pitch, v1_stored_at, v1_store = _validate_time_window(v1, epoch, label="V1 artifact")
    if v1.get("v1_freeze_hash") != epoch["v1_freeze_hash"]:
        raise ShadowValidationError("V1 artifact v1_freeze_hash does not match shadow epoch")
    _hash(v1.get("threshold_snapshot_hash"), "V1 artifact.threshold_snapshot_hash")
    v2_game_id = _text(v2.get("game_id"), "V2 artifact.game_id")
    if v2_game_id != v1["game_id"]:
        raise ShadowValidationError("game ID mismatch between V1 and V2 artifacts")
    v2_first_pitch, v2_stored_at, v2_store = _validate_time_window(v2, epoch, label="V2 artifact")
    if v2_first_pitch != first_pitch:
        raise ShadowValidationError("scheduled first pitch mismatch")
    if v1_store["revision"] != epoch["artifact_store_revision"]:
        raise ShadowValidationError("V1 artifact-store revision does not match shadow epoch")
    if v2_store["revision"] != epoch["artifact_store_revision"]:
        raise ShadowValidationError("V2 artifact-store revision does not match shadow epoch")
    if v2.get("threshold_snapshot_hash") != v1.get("threshold_snapshot_hash"):
        raise ShadowValidationError("threshold snapshot hash mismatch")
    _hash(v2.get("threshold_snapshot_hash"), "V2 artifact.threshold_snapshot_hash")
    _artifact_hash(v2, "V2 artifact")
    if v2.get("status") not in {"final", "final-lineup"} or v2.get("final_lineup") is not True:
        raise ShadowValidationError("V2 artifact is not a final-lineup capture")
    for key in _EPOCH_PINS:
        if v2.get(key) != epoch[key]:
            raise ShadowValidationError(f"V2 artifact {key} does not match shadow epoch")
    if v1_stored_at > first_pitch or v2_stored_at > first_pitch:
        raise ShadowValidationError("artifact store time is after first pitch")


def _parse_ledger(raw: bytes, target: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if raw and not raw.endswith(b"\n"):
        raise ShadowValidationError(
            f"enrollment ledger has a truncated final row: {target}"
        )
    try:
        lines = raw.decode("utf-8").splitlines()
    except UnicodeDecodeError as error:
        raise ShadowValidationError(f"cannot read enrollment ledger: {target}") from error
    for line_number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        row = _strict_json_bytes(
            line.encode("utf-8"),
            f"enrollment ledger line {line_number}",
        )
        rows.append(_validate_enrollment_row(row, line_number))
    seen = set()
    for row in rows:
        game_id = row["game_id"]
        if game_id in seen:
            raise ShadowValidationError(
                f"duplicate game ID in enrollment ledger: {game_id}"
            )
        seen.add(game_id)
    return rows


def _validate_enrollment_row(value: Any, line_number: int) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != _ENROLLMENT_FIELDS:
        raise ShadowValidationError(
            f"invalid enrollment ledger row {line_number}: fields mismatch"
        )
    if value["schema_version"] != ENROLLMENT_SCHEMA_VERSION:
        raise ShadowValidationError(
            f"invalid enrollment ledger row {line_number}: schema version"
        )
    _text(value["game_id"], f"enrollment row {line_number}.game_id")
    shadow_start = _kst(
        value["shadow_start"], f"enrollment row {line_number}.shadow_start"
    )
    first_pitch = _kst(
        value["scheduled_first_pitch"],
        f"enrollment row {line_number}.scheduled_first_pitch",
    )
    v1_stored = _kst(
        value["v1_stored_at"], f"enrollment row {line_number}.v1_stored_at"
    )
    v2_stored = _kst(
        value["v2_stored_at"], f"enrollment row {line_number}.v2_stored_at"
    )
    stored = _kst(value["stored_at"], f"enrollment row {line_number}.stored_at")
    if v1_stored >= first_pitch or v2_stored >= first_pitch:
        raise ShadowValidationError(
            f"invalid enrollment ledger row {line_number}: post-pitch store"
        )
    if v1_stored < shadow_start or v2_stored < shadow_start:
        raise ShadowValidationError(
            f"invalid enrollment ledger row {line_number}: predates shadow start"
        )
    if stored != max(v1_stored, v2_stored):
        raise ShadowValidationError(
            f"invalid enrollment ledger row {line_number}: stored_at mismatch"
        )
    for key in (
        "threshold_snapshot_hash",
        "v1_artifact_hash",
        "v2_artifact_hash",
        "v1_store_revision",
        "v2_store_revision",
    ):
        _hash(value[key], f"enrollment row {line_number}.{key}")
    pins = _mapping(
        value["epoch_pins"], f"enrollment row {line_number}.epoch_pins"
    )
    if set(pins) != set(_EPOCH_PINS):
        raise ShadowValidationError(
            f"invalid enrollment ledger row {line_number}: epoch pins"
        )
    _commit(
        pins["implementation_commit"],
        f"enrollment row {line_number}.epoch_pins.implementation_commit",
    )
    for key in set(_EPOCH_PINS) - {"implementation_commit"}:
        _hash(pins[key], f"enrollment row {line_number}.epoch_pins.{key}")
    return value


def _read_fd(file_descriptor: int) -> bytes:
    os.lseek(file_descriptor, 0, os.SEEK_SET)
    chunks = []
    while True:
        chunk = os.read(file_descriptor, 1024 * 1024)
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)


def _safe_relative_name(target: Path, label: str) -> str:
    if (
        target.is_absolute()
        or len(target.parts) != 1
        or target.name in {"", ".", ".."}
    ):
        raise ShadowValidationError(
            f"{label} must be one relative path component"
        )
    return target.name


def _duplicate_directory_fd(root_fd: int, label: str) -> int:
    if type(root_fd) is not int or root_fd < 0:
        raise ShadowValidationError(f"{label} root descriptor is invalid")
    descriptor = None
    try:
        descriptor = os.dup(root_fd)
        if not stat.S_ISDIR(os.fstat(descriptor).st_mode):
            raise ShadowValidationError(
                f"{label} root descriptor must reference a directory"
            )
        return descriptor
    except ShadowValidationError:
        if descriptor is not None:
            os.close(descriptor)
        raise
    except OSError as error:
        if descriptor is not None:
            os.close(descriptor)
        raise ShadowValidationError(
            f"cannot pin {label} root descriptor"
        ) from error


def _artifact_directory(
    target: Path,
    *,
    create: bool,
    root_fd: int | None,
    label: str,
) -> int:
    if root_fd is None:
        try:
            if create:
                target.parent.mkdir(parents=True, exist_ok=True)
            parent = target.parent.resolve(strict=True)
            return os.open(
                parent,
                os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0),
            )
        except (OSError, RuntimeError) as error:
            raise ShadowValidationError(
                f"cannot open {label} directory: {target.parent}"
            ) from error

    if (
        target.is_absolute()
        or not target.parts
        or any(part in {"", ".", ".."} for part in target.parts)
    ):
        raise ShadowValidationError(
            f"{label} path must stay beneath its pinned root"
        )
    directory_fd = _duplicate_directory_fd(root_fd, label)
    try:
        for component in target.parts[:-1]:
            if create:
                try:
                    os.mkdir(component, mode=0o755, dir_fd=directory_fd)
                except FileExistsError:
                    pass
            next_fd = os.open(
                component,
                os.O_RDONLY
                | os.O_DIRECTORY
                | getattr(os, "O_NOFOLLOW", 0),
                dir_fd=directory_fd,
            )
            os.close(directory_fd)
            directory_fd = next_fd
        return directory_fd
    except OSError as error:
        os.close(directory_fd)
        raise ShadowValidationError(
            f"cannot open {label} descendant directory"
        ) from error


def _write_immutable_file(
    target: Path,
    encoded: bytes,
    *,
    root_fd: int | None,
    label: str,
) -> Path:
    directory_fd = _artifact_directory(
        target,
        create=True,
        root_fd=root_fd,
        label=label,
    )
    temporary_fd = None
    temporary_name = None
    temporary_identity = None
    try:
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0)
        )
        for _attempt in range(32):
            temporary_name = f".{target.name}.{secrets.token_hex(16)}.tmp"
            try:
                temporary_fd = os.open(
                    temporary_name,
                    flags,
                    0o600,
                    dir_fd=directory_fd,
                )
                break
            except FileExistsError:
                continue
        if temporary_fd is None:
            raise FileExistsError(f"cannot allocate private {label} temp file")
        temporary_stat = os.fstat(temporary_fd)
        temporary_identity = (temporary_stat.st_dev, temporary_stat.st_ino)
        view = memoryview(encoded)
        while view:
            written = os.write(temporary_fd, view)
            if written <= 0:
                raise OSError(f"short {label} write")
            view = view[written:]
        os.fchmod(temporary_fd, 0o644)
        os.fsync(temporary_fd)
        try:
            os.link(
                temporary_name,
                target.name,
                src_dir_fd=directory_fd,
                dst_dir_fd=directory_fd,
                follow_symlinks=False,
            )
        except FileExistsError:
            existing_fd = _open_regular_file(
                target, directory_fd, os.O_RDONLY, label
            )
            try:
                opened = os.fstat(existing_fd)
                existing = _read_fd(existing_fd)
                named = os.stat(
                    target.name,
                    dir_fd=directory_fd,
                    follow_symlinks=False,
                )
            finally:
                os.close(existing_fd)
            if (
                (named.st_dev, named.st_ino)
                != (opened.st_dev, opened.st_ino)
            ):
                raise ShadowValidationError(
                    f"existing {label} was replaced after open"
                )
            if existing != encoded:
                raise FileExistsError(
                    f"{label} already contains different content: {target}"
                )
            return target
        published = os.stat(
            target.name,
            dir_fd=directory_fd,
            follow_symlinks=False,
        )
        if (published.st_dev, published.st_ino) != temporary_identity:
            raise OSError(f"published {label} does not match trusted temp inode")
        os.fsync(directory_fd)
        trusted = os.fstat(temporary_fd)
        named = os.stat(
            target.name,
            dir_fd=directory_fd,
            follow_symlinks=False,
        )
        if (
            not stat.S_ISREG(named.st_mode)
            or (named.st_dev, named.st_ino)
            != (trusted.st_dev, trusted.st_ino)
        ):
            raise OSError(f"published {label} was replaced during directory fsync")
        return target
    finally:
        cleanup_errors = []
        if temporary_fd is not None:
            try:
                os.close(temporary_fd)
            except Exception as error:
                cleanup_errors.append(error)
        retained_owned_temp = False
        if temporary_name is not None and temporary_identity is not None:
            try:
                retained = os.stat(
                    temporary_name,
                    dir_fd=directory_fd,
                    follow_symlinks=False,
                )
                retained_owned_temp = (
                    retained.st_dev,
                    retained.st_ino,
                ) == temporary_identity
            except FileNotFoundError:
                pass
            except Exception as error:
                cleanup_errors.append(error)
        if retained_owned_temp:
            try:
                os.unlink(temporary_name, dir_fd=directory_fd)
            except FileNotFoundError:
                pass
            except Exception as error:
                cleanup_errors.append(error)
            else:
                try:
                    os.fsync(directory_fd)
                except Exception as error:
                    cleanup_errors.append(error)
        try:
            os.close(directory_fd)
        except Exception as error:
            cleanup_errors.append(error)
        if cleanup_errors:
            if len(cleanup_errors) == 1:
                raise cleanup_errors[0]
            raise ExceptionGroup(f"{label} cleanup failures", cleanup_errors)


def _ledger_directory(
    target: Path,
    *,
    create: bool,
    root_fd: int | None = None,
    label: str = "enrollment ledger",
) -> int:
    if root_fd is not None:
        _safe_relative_name(target, label)
        return _duplicate_directory_fd(root_fd, label)
    try:
        if create:
            target.parent.mkdir(parents=True, exist_ok=True)
        parent = target.parent.resolve(strict=True)
        descriptor = os.open(
            parent,
            os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0),
        )
    except (OSError, RuntimeError) as error:
        raise ShadowValidationError(
            f"cannot open {label} directory: {target.parent}"
        ) from error
    return descriptor


def _open_regular_file(
    target: Path,
    directory_fd: int,
    flags: int,
    label: str,
    mode: int = 0o644,
) -> int:
    try:
        descriptor = os.open(
            target.name,
            flags | getattr(os, "O_NOFOLLOW", 0),
            mode,
            dir_fd=directory_fd,
        )
    except OSError as error:
        raise ShadowValidationError(f"cannot open {label}: {target}") from error
    try:
        opened = os.fstat(descriptor)
    except OSError as error:
        os.close(descriptor)
        raise ShadowValidationError(
            f"cannot inspect {label}: {target}"
        ) from error
    if not stat.S_ISREG(opened.st_mode):
        os.close(descriptor)
        raise ShadowValidationError(f"{label} must be a regular file")
    return descriptor


def _open_ledger(target: Path, directory_fd: int, *, create: bool) -> int | None:
    flags = os.O_RDWR | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    if create:
        flags |= os.O_CREAT
    descriptor = None
    for attempt in range(32 if create else 1):
        try:
            descriptor = os.open(
                target.name, flags, 0o644, dir_fd=directory_fd
            )
            break
        except FileNotFoundError:
            if not create:
                return None
            if attempt == 31:
                raise ShadowValidationError(
                    f"cannot open enrollment ledger: {target}"
                )
        except OSError as error:
            raise ShadowValidationError(
                f"cannot open enrollment ledger: {target}"
            ) from error
    if descriptor is None:
        raise ShadowValidationError(f"cannot open enrollment ledger: {target}")
    try:
        opened = os.fstat(descriptor)
    except OSError as error:
        os.close(descriptor)
        raise ShadowValidationError(
            f"cannot inspect enrollment ledger: {target}"
        ) from error
    if not stat.S_ISREG(opened.st_mode):
        os.close(descriptor)
        raise ShadowValidationError("enrollment ledger must be a regular file")
    return descriptor


def _verify_open_entry(
    target: Path,
    directory_fd: int,
    descriptor: int,
    label: str,
) -> None:
    opened = os.fstat(descriptor)
    try:
        named = os.stat(
            target.name,
            dir_fd=directory_fd,
            follow_symlinks=False,
        )
    except FileNotFoundError as error:
        raise ShadowValidationError(f"{label} was replaced after open") from error
    if (
        not stat.S_ISREG(named.st_mode)
        or (named.st_dev, named.st_ino) != (opened.st_dev, opened.st_ino)
    ):
        raise ShadowValidationError(f"{label} was replaced after open")


def _validate_ledger_epoch(
    rows: list[dict[str, Any]], epoch: Mapping[str, Any]
) -> None:
    expected_pins = {key: epoch[key] for key in _EPOCH_PINS}
    for index, row in enumerate(rows, 1):
        if row["shadow_start"] != epoch["shadow_start"]:
            raise ShadowValidationError(
                f"enrollment ledger row {index} shadow epoch mismatch"
            )
        if row["epoch_pins"] != expected_pins:
            raise ShadowValidationError(
                f"enrollment ledger row {index} epoch pins mismatch"
            )
        if (
            row["v1_store_revision"] != epoch["artifact_store_revision"]
            or row["v2_store_revision"] != epoch["artifact_store_revision"]
        ):
            raise ShadowValidationError(
                f"enrollment ledger row {index} artifact store epoch mismatch"
            )


def _write_all(descriptor: int, encoded: bytes) -> None:
    view = memoryview(encoded)
    while view:
        written = os.write(descriptor, view)
        if written <= 0:
            raise OSError("short enrollment ledger append")
        view = view[written:]


def _rollback_append(descriptor: int, original_size: int) -> None:
    os.ftruncate(descriptor, original_size)
    os.fsync(descriptor)


def _read_ledger(
    path: str | Path, *, root_fd: int | None = None
) -> list[dict[str, Any]]:
    target = Path(path)
    try:
        directory_fd = _ledger_directory(
            target, create=False, root_fd=root_fd
        )
    except ShadowValidationError:
        if root_fd is None and not target.parent.exists():
            return []
        raise
    descriptor = None
    locked = False
    try:
        descriptor = _open_ledger(target, directory_fd, create=False)
        if descriptor is None:
            return []
        fcntl.flock(descriptor, fcntl.LOCK_SH)
        locked = True
        return _parse_ledger(_read_fd(descriptor), target)
    finally:
        try:
            if descriptor is not None and locked:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            try:
                if descriptor is not None:
                    os.close(descriptor)
            finally:
                os.close(directory_fd)


def load_enrollment_ledger(
    path: str | Path, *, root_fd: int | None = None
) -> tuple[dict[str, Any], ...]:
    return tuple(_read_ledger(path, root_fd=root_fd))


def enroll_shadow_game(
    v1: Mapping[str, Any],
    v2: Mapping[str, Any],
    shadow_start: str | Path | Mapping[str, Any],
    ledger: str | Path,
    *,
    idempotent: bool = False,
    root_fd: int | None = None,
) -> dict[str, Any]:
    """Validate and append one game to the prospective enrollment ledger."""

    epoch = validate_shadow_start(shadow_start)
    validate_v2_epoch(v1, v2, epoch)
    game_id = v1["game_id"]
    v1_store = _artifact_store(v1, "V1 artifact")
    v2_store = _artifact_store(v2, "V2 artifact")
    first_pitch = _kst(v1["scheduled_first_pitch"], "scheduled_first_pitch")
    enrollment_stored_at = max(
        _kst(v1_store["stored_at"], "V1 artifact store time"),
        _kst(v2_store["stored_at"], "V2 artifact store time"),
    )
    record = {
        "schema_version": ENROLLMENT_SCHEMA_VERSION,
        "game_id": game_id,
        "shadow_start": epoch["shadow_start"],
        "scheduled_first_pitch": first_pitch.isoformat(),
        "threshold_snapshot_hash": v1["threshold_snapshot_hash"],
        "v1_artifact_hash": v1["artifact_hash"],
        "v2_artifact_hash": v2["artifact_hash"],
        "v1_store_revision": v1_store["revision"],
        "v2_store_revision": v2_store["revision"],
        "v1_stored_at": v1_store["stored_at"],
        "v2_stored_at": v2_store["stored_at"],
        "stored_at": enrollment_stored_at.isoformat(),
        "epoch_pins": {key: epoch[key] for key in _EPOCH_PINS},
    }
    target = Path(ledger)
    directory_fd = _ledger_directory(target, create=True, root_fd=root_fd)
    descriptor = None
    locked = False
    try:
        descriptor = _open_ledger(target, directory_fd, create=True)
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        locked = True
        original_size = os.fstat(descriptor).st_size
        try:
            _verify_open_entry(
                target, directory_fd, descriptor, "enrollment ledger"
            )
            rows = _parse_ledger(_read_fd(descriptor), target)
            _validate_ledger_epoch(rows, epoch)
            existing = [row for row in rows if row["game_id"] == game_id]
            if existing:
                if idempotent and existing[0] == record:
                    _verify_open_entry(
                        target,
                        directory_fd,
                        descriptor,
                        "enrollment ledger",
                    )
                    return existing[0]
                raise ShadowValidationError(
                    f"append-only enrollment cannot replace game ID: {game_id}"
                )
            os.lseek(descriptor, 0, os.SEEK_END)
            _write_all(descriptor, _canonical_bytes(record))
            os.fsync(descriptor)
            _verify_open_entry(
                target, directory_fd, descriptor, "enrollment ledger"
            )
            os.fsync(directory_fd)
            _verify_open_entry(
                target, directory_fd, descriptor, "enrollment ledger"
            )
            return record
        except Exception as error:
            try:
                _rollback_append(descriptor, original_size)
            except Exception as rollback_error:
                raise ShadowValidationError(
                    "enrollment append failed and rollback failed"
                ) from ExceptionGroup(
                    "enrollment transaction failures",
                    [error, rollback_error],
                )
            if isinstance(error, ShadowValidationError):
                raise
            raise ShadowValidationError(
                f"cannot append enrollment ledger: {target}"
            ) from error
    finally:
        try:
            if descriptor is not None and locked:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            try:
                if descriptor is not None:
                    os.close(descriptor)
            finally:
                os.close(directory_fd)


def shadow_start_time(value: str | Path | Mapping[str, Any]) -> datetime:
    return _kst(validate_shadow_start(value)["shadow_start"], "shadow_start")


def is_after_shadow_start(first_pitch: datetime, shadow_start: str | Path | Mapping[str, Any]) -> bool:
    if first_pitch.tzinfo is None or first_pitch.utcoffset() != timedelta(hours=9):
        raise ShadowValidationError("first pitch must be a KST timestamp")
    return first_pitch >= shadow_start_time(shadow_start)


__all__ = [
    "ENROLLMENT_SCHEMA_VERSION",
    "KST",
    "ShadowValidationError",
    "capture_v1_artifact",
    "canonical_json_hash",
    "enroll_shadow_game",
    "is_after_shadow_start",
    "load_enrollment_ledger",
    "load_shadow_start",
    "shadow_start_time",
    "validate_shadow_start",
    "validate_v1_for_comparison",
    "validate_v2_epoch",
    "write_shadow_start",
    "write_v1_capture",
]
