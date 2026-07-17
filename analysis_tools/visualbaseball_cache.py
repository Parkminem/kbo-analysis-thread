from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import io
import inspect
import json
import math
import os
import re
import secrets
import stat
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO

try:
    import fcntl
except ImportError:  # pragma: no cover - exercised only on unsupported platforms.
    fcntl = None  # type: ignore[assignment]


MAX_MANIFEST_BYTES = 4 * 1024 * 1024
MAX_MANIFEST_LINE_BYTES = 64 * 1024
MAX_MANIFEST_ROWS = 10_000
MAX_MANIFEST_TEXT = 4096
_MANIFEST_FIELDS = frozenset({
    "game_date",
    "phase",
    "game_key",
    "safe_game_key",
    "fetched_at",
    "source_url",
    "lineup_version",
    "raw_path",
    "normalized_path",
    "row_count",
    "raw_sha256",
    "normalized_sha256",
})
_HAS_REQUIRED_DIR_FD = all(
    function in os.supports_dir_fd
    for function in (os.open, os.mkdir, os.rmdir, os.unlink, os.stat)
)
try:
    _REPLACE_PARAMETERS = inspect.signature(os.replace).parameters
    _HAS_DESCRIPTOR_REPLACE = (
        "src_dir_fd" in _REPLACE_PARAMETERS and "dst_dir_fd" in _REPLACE_PARAMETERS
    )
except (TypeError, ValueError):
    _HAS_DESCRIPTOR_REPLACE = False


@dataclass(frozen=True)
class SnapshotPaths:
    raw_path: Path
    normalized_path: Path
    manifest_path: Path


class VisualBaseballCacheIntegrityError(RuntimeError):
    """The Visual Baseball files do not match one unique manifest commit."""


class VisualBaseballCacheDurabilityError(VisualBaseballCacheIntegrityError):
    """A required filesystem durability operation failed or is unsupported."""


class VisualBaseballCacheConfigurationError(VisualBaseballCacheIntegrityError):
    """The platform cannot provide the required descriptor-relative safety."""


@dataclass
class _CacheDirectoryHandles:
    fds: list[int]
    root_fd: int
    date_fd: int
    phase_fd: int | None = None
    raw_fd: int | None = None
    normalized_fd: int | None = None

    def retain(self, descriptor: int) -> int:
        self.fds.append(descriptor)
        return descriptor

    def open_phase(self, phase: str, *, create: bool) -> None:
        self.phase_fd = self.retain(
            _open_directory_at(self.date_fd, phase, create=create)
        )
        self.raw_fd = self.retain(
            _open_directory_at(self.phase_fd, "raw", create=create)
        )
        self.normalized_fd = self.retain(
            _open_directory_at(self.phase_fd, "normalized", create=create)
        )

    def open_phase_for_read(self, phase: str) -> None:
        self.phase_fd = self.retain(
            _open_directory_at(self.date_fd, phase, create=False)
        )
        try:
            self.raw_fd = self.retain(
                _open_directory_at(self.phase_fd, "raw", create=False)
            )
        except FileNotFoundError:
            self.raw_fd = None
        try:
            self.normalized_fd = self.retain(
                _open_directory_at(self.phase_fd, "normalized", create=False)
            )
        except FileNotFoundError:
            self.normalized_fd = None

    def close(self) -> None:
        _close_fds(self.fds)


def _close_fds(descriptors: list[int]) -> None:
    """Close every retained descriptor before reporting the first close error."""
    first_error: OSError | None = None
    while descriptors:
        try:
            os.close(descriptors.pop())
        except OSError as error:
            if first_error is None:
                first_error = error
    if first_error is not None:
        raise VisualBaseballCacheIntegrityError(
            "Visual Baseball cache directory descriptors could not be closed"
        ) from first_error


class VisualBaseballCache:
    """Persist Visual Baseball snapshots for analysis and postgame review."""

    def __init__(self, root: Path | str = Path("cache/visualbaseball")):
        self._root_spec = os.fspath(root)
        self.root = Path(root)

    def save_snapshot(
        self,
        *,
        game_date: str,
        phase: str,
        game_key: str,
        payload: dict[str, Any] | list[dict[str, Any]],
        fetched_at: str | None = None,
        source_url: str = "https://visualbaseball.com/",
        lineup_version: str | None = None,
        overwrite: bool = False,
    ) -> SnapshotPaths:
        paths = self._paths(game_date=game_date, phase=phase, game_key=game_key)
        fetched_at = fetched_at or datetime.now().astimezone().isoformat(timespec="seconds")
        metadata = {
            "game_date": game_date,
            "phase": phase,
            "game_key": game_key,
            "safe_game_key": self.safe_game_key(game_key),
            "fetched_at": fetched_at,
            "source_url": source_url,
            "lineup_version": lineup_version,
        }
        envelope = {"metadata": metadata, "payload": payload}
        rows = self.normalize_payload(payload, metadata)
        raw_bytes = (json.dumps(envelope, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
        normalized_bytes = "".join(
            json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in rows
        ).encode("utf-8")
        manifest_record = {
            **metadata,
            "raw_path": str(paths.raw_path),
            "normalized_path": str(paths.normalized_path),
            "row_count": len(rows),
            "raw_sha256": hashlib.sha256(raw_bytes).hexdigest(),
            "normalized_sha256": hashlib.sha256(normalized_bytes).hexdigest(),
        }
        raw_leaf = f"{metadata['safe_game_key']}.json"
        normalized_leaf = f"{metadata['safe_game_key']}.jsonl"
        with _open_cache_date(self._root_spec, game_date, create=True) as handles:
            with _manifest_lock(handles.date_fd, exclusive=True):
                handles.open_phase(phase, create=True)
                raw_fd = _required_fd(handles.raw_fd)
                normalized_fd = _required_fd(handles.normalized_fd)
                manifest_lines: list[bytes] = []
                manifest_records = _read_manifest_at(
                    handles.date_fd,
                    game_date,
                    missing_ok=True,
                    repair_paths=paths if overwrite else None,
                    captured_lines=manifest_lines,
                )
                previous_manifest = (
                    b"".join(manifest_lines) if manifest_records is not None else None
                )
                records = manifest_records or []
                matching_records = _manifest_records_for_paths(records, paths)
                committed = bool(matching_records)
                committed_error: VisualBaseballCacheIntegrityError | None = None
                if len(matching_records) > 1:
                    committed_error = VisualBaseballCacheIntegrityError(
                        "Visual Baseball snapshot has duplicate manifest commits"
                    )
                elif committed:
                    try:
                        _verified_snapshot_bytes(
                            raw_fd,
                            normalized_fd,
                            raw_leaf,
                            normalized_leaf,
                            matching_records[0],
                        )
                    except VisualBaseballCacheIntegrityError as error:
                        committed_error = error
                if committed_error is not None and not overwrite:
                    raise committed_error
                if committed and committed_error is None and not overwrite:
                    raise FileExistsError(
                        f"snapshot already exists: {paths.raw_path}. "
                        "Pass overwrite=True only when intentionally replacing it."
                    )
                previous_raw = (
                    _read_optional_bytes_at(raw_fd, raw_leaf, "raw snapshot")
                    if committed
                    else None
                )
                previous_normalized = (
                    _read_optional_bytes_at(
                        normalized_fd, normalized_leaf, "normalized snapshot"
                    )
                    if committed
                    else None
                )
                if not committed:
                    _remove_published_file(raw_fd, raw_leaf)
                    _remove_published_file(normalized_fd, normalized_leaf)
                next_manifest_bytes = _manifest_bytes_with_replacement(
                    records, paths, manifest_record
                )

                raw_temp: str | None = None
                normalized_temp: str | None = None
                manifest_temp: str | None = None
                publication_started = False
                manifest_published = False
                try:
                    raw_temp = _write_temp(raw_fd, raw_leaf, raw_bytes)
                    normalized_temp = _write_temp(
                        normalized_fd, normalized_leaf, normalized_bytes
                    )
                    _replace_at(raw_fd, raw_temp, raw_leaf)
                    raw_temp = None
                    publication_started = True
                    _replace_at(normalized_fd, normalized_temp, normalized_leaf)
                    normalized_temp = None
                    _fsync_fd(raw_fd)
                    _fsync_fd(normalized_fd)
                    manifest_temp = _write_temp(
                        handles.date_fd, "manifest.jsonl", next_manifest_bytes
                    )
                    _replace_at(handles.date_fd, manifest_temp, "manifest.jsonl")
                    manifest_temp = None
                    manifest_published = True
                    _fsync_fd(handles.date_fd)
                except Exception:
                    try:
                        if publication_started:
                            if committed:
                                _replace_with_bytes(raw_fd, raw_leaf, previous_raw)
                                _replace_with_bytes(
                                    normalized_fd, normalized_leaf, previous_normalized
                                )
                            else:
                                _remove_published_file(raw_fd, raw_leaf)
                                _remove_published_file(normalized_fd, normalized_leaf)
                        if manifest_published:
                            if previous_manifest is None:
                                _remove_published_file(
                                    handles.date_fd, "manifest.jsonl"
                                )
                            else:
                                _replace_with_bytes(
                                    handles.date_fd,
                                    "manifest.jsonl",
                                    previous_manifest,
                                )
                    except Exception as rollback_error:
                        raise VisualBaseballCacheDurabilityError(
                            "Visual Baseball snapshot rollback could not be made durable"
                        ) from rollback_error
                    raise
                finally:
                    for descriptor, temp_leaf in (
                        (raw_fd, raw_temp),
                        (normalized_fd, normalized_temp),
                        (handles.date_fd, manifest_temp),
                    ):
                        if temp_leaf is not None:
                            _remove_if_file(descriptor, temp_leaf)

        return paths

    def load_snapshot(self, *, game_date: str, phase: str, game_key: str) -> dict[str, Any]:
        paths = self._paths(game_date=game_date, phase=phase, game_key=game_key)
        raw_leaf = f"{self.safe_game_key(game_key)}.json"
        normalized_leaf = f"{self.safe_game_key(game_key)}.jsonl"
        try:
            context = _open_cache_date(self._root_spec, game_date, create=False)
            with context as handles:
                with _manifest_lock(handles.date_fd, exclusive=False):
                    records = _read_manifest_at(
                        handles.date_fd, game_date, missing_ok=True
                    )
                    try:
                        handles.open_phase_for_read(phase)
                    except FileNotFoundError as error:
                        if records is None:
                            raise FileNotFoundError(
                                f"snapshot not found: {paths.raw_path}"
                            ) from error
                        raise VisualBaseballCacheIntegrityError(
                            "Visual Baseball manifest claims missing snapshot directories"
                        ) from error
                    if records is None:
                        raw_exists = handles.raw_fd is not None and _entry_exists_at(
                            handles.raw_fd, raw_leaf
                        )
                        normalized_exists = (
                            handles.normalized_fd is not None
                            and _entry_exists_at(handles.normalized_fd, normalized_leaf)
                        )
                        if raw_exists or normalized_exists:
                            raise VisualBaseballCacheIntegrityError(
                                "Visual Baseball snapshot files exist without a manifest commit"
                            )
                        raise FileNotFoundError(f"snapshot not found: {paths.raw_path}")
                    raw_fd = _required_fd(handles.raw_fd)
                    normalized_fd = _required_fd(handles.normalized_fd)
                    matching = _manifest_records_for_paths(records, paths)
                    if len(matching) != 1:
                        raise VisualBaseballCacheIntegrityError(
                            "Visual Baseball snapshot requires one unique manifest commit"
                        )
                    raw_bytes = _verified_snapshot_bytes(
                        raw_fd,
                        normalized_fd,
                        raw_leaf,
                        normalized_leaf,
                        matching[0],
                    )
        except FileNotFoundError as error:
            raise FileNotFoundError(f"snapshot not found: {paths.raw_path}") from error
        try:
            snapshot = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise VisualBaseballCacheIntegrityError(
                "Visual Baseball raw snapshot is not valid JSON"
            ) from error
        if not isinstance(snapshot, dict):
            raise VisualBaseballCacheIntegrityError(
                "Visual Baseball raw snapshot envelope must be an object"
            )
        return snapshot

    def manifest_records(self, *, game_date: str) -> list[dict[str, Any]]:
        _validate_component(game_date, "game date")
        try:
            context = _open_cache_date(self._root_spec, game_date, create=False)
            with context as handles:
                with _manifest_lock(handles.date_fd, exclusive=False):
                    return _read_manifest_at(
                        handles.date_fd, game_date, missing_ok=True
                    ) or []
        except FileNotFoundError:
            return []

    def _paths(self, *, game_date: str, phase: str, game_key: str) -> SnapshotPaths:
        _validate_component(game_date, "game date")
        _validate_component(phase, "snapshot phase")
        safe_key = self.safe_game_key(game_key)
        _validate_component(safe_key, "safe game key")
        base = self.root / game_date / phase
        return SnapshotPaths(
            raw_path=base / "raw" / f"{safe_key}.json",
            normalized_path=base / "normalized" / f"{safe_key}.jsonl",
            manifest_path=self.root / game_date / "manifest.jsonl",
        )

    @staticmethod
    def safe_game_key(game_key: str) -> str:
        key = re.sub(r"[^\w.-]+", "_", game_key.strip(), flags=re.UNICODE)
        key = re.sub(r"_+", "_", key).strip("_")
        return key or "game"

    @classmethod
    def normalize_payload(
        cls,
        payload: dict[str, Any] | list[dict[str, Any]],
        metadata: dict[str, Any],
    ) -> list[dict[str, Any]]:
        source_rows = cls._extract_rows(payload)
        rows: list[dict[str, Any]] = []
        for raw in source_rows:
            if not isinstance(raw, dict):
                continue
            pitch_source = cls._response_source(raw, "pitch_responses", "stuffStats")
            pitch_responses = cls._normalize_responses(
                pitch_source,
                raw=raw,
                metadata=metadata,
                label_keys=("label", "stuff", "pitch_type"),
                opportunity_keys=("opportunities", "total"),
                response_name="pitch",
            )
            velocity_source = cls._response_source(raw, "velocity_responses", "velocityAvg")
            velocity_responses = cls._normalize_responses(
                velocity_source,
                raw=raw,
                metadata=metadata,
                label_keys=("label", "band", "velocity_band"),
                opportunity_keys=("opportunities", "abs"),
                response_name="velocity",
            )
            pitch_scalar = cls._first(
                raw,
                "pitch_type_avg",
                "pitch_avg",
                "pitch_response_avg",
                "pitchTypeAvg",
                "구종타율",
            )
            velocity_scalar = cls._first_scalar(
                raw,
                "velocity_avg",
                "velocity_response_avg",
                "speed_avg",
                "velocityAvg",
                "구속타율",
            )
            pitch_scalar = cls._validate_legacy_avg(pitch_scalar, "pitch_type_avg")
            velocity_scalar = cls._validate_legacy_avg(velocity_scalar, "velocity_avg")
            pitch_sample = cls._first(raw, "pitch_sample", "pitch_ab", "pitchSample")
            velocity_sample = cls._first(
                raw,
                "velocity_sample",
                "velocity_ab",
                "velocitySample",
            )
            pitch_sample = cls._validate_legacy_sample(pitch_sample, "pitch_sample")
            velocity_sample = cls._validate_legacy_sample(velocity_sample, "velocity_sample")
            if pitch_responses:
                pitch_scalar = pitch_scalar if pitch_scalar is not None else cls._weighted_avg(pitch_responses)
                pitch_sample = pitch_sample if pitch_sample is not None else sum(item["opportunities"] for item in pitch_responses)
            if velocity_responses:
                velocity_scalar = velocity_scalar if velocity_scalar is not None else cls._weighted_avg(velocity_responses)
                velocity_sample = velocity_sample if velocity_sample is not None else sum(item["opportunities"] for item in velocity_responses)
            row = {
                "snapshot_date": metadata["game_date"],
                "snapshot_phase": metadata["phase"],
                "game_key": metadata["game_key"],
                "fetched_at": metadata["fetched_at"],
                "source_url": metadata["source_url"],
                "lineup_version": metadata.get("lineup_version"),
                "team": cls._first(raw, "team", "team_name", "club"),
                "lineup_slot": cls._first(raw, "lineup_slot", "batting_order", "order", "slot"),
                "hitter": cls._first(raw, "hitter", "batter", "player", "player_name", "name"),
                "pitcher": cls._first(raw, "pitcher", "opposing_pitcher", "starter"),
                "pitch_type_avg": pitch_scalar,
                "velocity_avg": velocity_scalar,
                "pitch_sample": pitch_sample,
                "velocity_sample": velocity_sample,
                "pitch_responses": pitch_responses,
                "velocity_responses": velocity_responses,
            }
            rows.append(row)
        return rows

    @staticmethod
    def _extract_rows(payload: dict[str, Any] | list[dict[str, Any]]) -> list[Any]:
        if isinstance(payload, list):
            return payload
        for key in ("batters", "rows", "data", "items", "lineup"):
            value = payload.get(key)
            if isinstance(value, list):
                return value
        return []

    @staticmethod
    def _first(row: dict[str, Any], *keys: str) -> Any:
        for key in keys:
            if key in row:
                return row[key]
        return None

    @staticmethod
    def _first_scalar(row: dict[str, Any], *keys: str) -> Any:
        for key in keys:
            if key in row and not isinstance(row[key], (dict, list, tuple)):
                return row[key]
        return None

    @staticmethod
    def _response_source(row: dict[str, Any], primary: str, legacy: str) -> Any:
        if primary in row and row[primary] is not None:
            return row[primary]
        if legacy in row and row[legacy] is not None:
            return row[legacy]
        return []

    @classmethod
    def _normalize_responses(
        cls,
        value: Any,
        *,
        raw: dict[str, Any],
        metadata: dict[str, Any],
        label_keys: tuple[str, ...],
        opportunity_keys: tuple[str, ...],
        response_name: str,
    ) -> list[dict[str, Any]]:
        if not isinstance(value, list):
            raise ValueError(f"{response_name} responses must be an array")
        if len(value) > 256:
            raise ValueError(f"{response_name} response count exceeds maximum")
        result: list[dict[str, Any]] = []
        seen: set[str] = set()
        profile_url = cls._first(raw, "profile_url", "profileUrl", "url")
        for item in value:
            if not isinstance(item, dict):
                raise ValueError(f"{response_name} response must be an object")
            label = cls._first(item, *label_keys)
            if not isinstance(label, str) or not label.strip() or len(label) > 128:
                raise ValueError(f"{response_name} response label is invalid")
            label = label.strip()
            if label in seen:
                raise ValueError(f"duplicate {response_name} response label")
            opportunities = cls._first(item, *opportunity_keys)
            if type(opportunities) is not int or opportunities < 0:
                raise ValueError(f"{response_name} opportunities must be a nonnegative integer")
            avg = cls._first(item, "avg", "average", "AVG")
            if type(avg) not in (int, float) or type(avg) is bool or not math.isfinite(float(avg)) or not 0 <= float(avg) <= 1:
                raise ValueError(f"{response_name} AVG must be between 0 and 1")
            result.append(
                {
                    "label": label,
                    "avg": float(avg),
                    "opportunities": opportunities,
                    "profile_url": cls._first(item, "profile_url", "profileUrl") or profile_url,
                    "fetched_at": metadata["fetched_at"],
                }
            )
            seen.add(label)
        return result

    @staticmethod
    def _weighted_avg(responses: list[dict[str, Any]]) -> float | None:
        opportunities = sum(item["opportunities"] for item in responses)
        if opportunities == 0:
            return None
        return sum(item["avg"] * item["opportunities"] for item in responses) / opportunities

    @staticmethod
    def _validate_legacy_avg(value: Any, label: str) -> float | None:
        if value is None:
            return None
        if type(value) not in (int, float) or type(value) is bool or not math.isfinite(float(value)) or not 0 <= float(value) <= 1:
            raise ValueError(f"{label} must be a finite number between 0 and 1")
        return float(value)

    @staticmethod
    def _validate_legacy_sample(value: Any, label: str) -> int | None:
        if value is None:
            return None
        if type(value) is not int or value < 0:
            raise ValueError(f"{label} must be an actual nonnegative integer opportunity count")
        return value


@contextmanager
def _manifest_lock(date_fd: int, *, exclusive: bool):
    """Lock one date manifest; callers never acquire more than one date lock."""
    if fcntl is None:
        raise VisualBaseballCacheConfigurationError(
            "advisory file locking is unsupported"
        )
    lock_fd = _open_lock_at(date_fd)
    operation = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
    try:
        fcntl.flock(lock_fd, operation)
        try:
            yield
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
    finally:
        os.close(lock_fd)


@contextmanager
def _open_cache_date(root: Path | str, game_date: str, *, create: bool):
    _require_secure_filesystem_support()
    _validate_component(game_date, "game date")
    anchor, parts = _split_root(root)
    fds: list[int] = []
    handles: _CacheDirectoryHandles | None = None
    try:
        current_fd = os.open(anchor, _directory_open_flags())
        fds.append(current_fd)
        for component in parts:
            current_fd = _open_directory_at(current_fd, component, create=create)
            fds.append(current_fd)
        root_fd = current_fd
        date_fd = _open_directory_at(root_fd, game_date, create=create)
        fds.append(date_fd)
        handles = _CacheDirectoryHandles(fds, root_fd, date_fd)
        yield handles
    finally:
        if handles is not None:
            handles.close()
        else:
            _close_fds(fds)


def _require_secure_filesystem_support() -> None:
    required_constants = ("O_DIRECTORY", "O_NOFOLLOW", "O_NONBLOCK")
    if os.name != "posix" or any(
        type(getattr(os, name, None)) is not int for name in required_constants
    ) or fcntl is None:
        raise VisualBaseballCacheConfigurationError(
            "descriptor-relative no-follow cache operations are unsupported"
        )
    if not _HAS_REQUIRED_DIR_FD:
        raise VisualBaseballCacheConfigurationError(
            "required descriptor-relative filesystem operations are unsupported"
        )
    if not _HAS_DESCRIPTOR_REPLACE:
        raise VisualBaseballCacheConfigurationError(
            "descriptor-relative replace is unsupported"
        )


def _split_root(root: Path | str) -> tuple[str, tuple[str, ...]]:
    raw = os.fspath(root)
    if type(raw) is not str or not raw or "\x00" in raw:
        raise VisualBaseballCacheIntegrityError("Visual Baseball cache root is invalid")
    absolute = raw.startswith(os.sep)
    components = raw.split(os.sep)
    if absolute:
        components = components[1:]
    if not components or any(not component for component in components):
        raise VisualBaseballCacheIntegrityError(
            "Visual Baseball cache root contains an empty component"
        )
    for component in components:
        _validate_component(component, "cache root component")
    return (os.sep if absolute else ".", tuple(components))


def _validate_component(component: Any, label: str) -> str:
    if (
        type(component) is not str
        or not component
        or component in (".", "..")
        or os.sep in component
        or (os.altsep is not None and os.altsep in component)
        or "\x00" in component
        or len(os.fsencode(component)) > 255
    ):
        raise VisualBaseballCacheIntegrityError(f"{label} is not a safe path component")
    return component


def _directory_open_flags() -> int:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    return flags


def _open_directory_at(parent_fd: int, component: str, *, create: bool) -> int:
    _validate_component(component, "cache directory component")
    try:
        return _open_existing_directory_at(parent_fd, component)
    except FileNotFoundError:
        if not create:
            raise
    created = False
    try:
        os.mkdir(component, dir_fd=parent_fd)
        created = True
    except FileExistsError:
        pass
    except OSError as error:
        raise VisualBaseballCacheIntegrityError(
            f"Visual Baseball cache directory could not be created: {component}"
        ) from error
    try:
        _fsync_fd(parent_fd)
    except Exception:
        _recover_directory_creation(parent_fd, component, created=created)
        raise
    return _open_existing_directory_at(parent_fd, component)


def _open_existing_directory_at(parent_fd: int, component: str) -> int:
    try:
        descriptor = os.open(
            component, _directory_open_flags(), dir_fd=parent_fd
        )
    except FileNotFoundError:
        raise
    except OSError as error:
        raise VisualBaseballCacheIntegrityError(
            f"Visual Baseball cache component is not a real directory: {component}"
        ) from error
    try:
        if not stat.S_ISDIR(os.fstat(descriptor).st_mode):
            raise VisualBaseballCacheIntegrityError(
                f"Visual Baseball cache component is not a directory: {component}"
            )
    except Exception:
        os.close(descriptor)
        raise
    return descriptor


def _recover_directory_creation(parent_fd: int, component: str, *, created: bool) -> None:
    try:
        if created:
            try:
                os.rmdir(component, dir_fd=parent_fd)
            except OSError:
                pass
        _fsync_fd(parent_fd)
    except Exception as error:
        raise VisualBaseballCacheDurabilityError(
            "Visual Baseball directory creation recovery could not be made durable"
        ) from error


def _open_lock_at(date_fd: int) -> int:
    leaf = ".manifest.jsonl.lock"
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    descriptor: int | None = None
    for _ in range(32):
        try:
            descriptor = os.open(leaf, flags, dir_fd=date_fd)
            break
        except FileNotFoundError:
            try:
                descriptor = os.open(
                    leaf,
                    flags | os.O_CREAT | os.O_EXCL,
                    0o600,
                    dir_fd=date_fd,
                )
            except FileExistsError:
                continue
            except OSError as error:
                raise VisualBaseballCacheIntegrityError(
                    "Visual Baseball manifest lock cannot be created safely"
                ) from error
            try:
                _fsync_fd(date_fd)
            except Exception:
                os.close(descriptor)
                _remove_if_file(date_fd, leaf)
                _fsync_fd(date_fd)
                raise
            break
        except OSError as error:
            raise VisualBaseballCacheIntegrityError(
                "Visual Baseball manifest lock is not a safe regular file"
            ) from error
    if descriptor is None:
        raise VisualBaseballCacheIntegrityError(
            "Visual Baseball manifest lock creation race limit exceeded"
        )
    try:
        if not _is_regular_fd(descriptor):
            raise VisualBaseballCacheIntegrityError(
                "Visual Baseball manifest lock is not a regular file"
            )
    except Exception:
        os.close(descriptor)
        raise
    return descriptor


def _read_manifest_at(
    date_fd: int,
    expected_date: str,
    *,
    missing_ok: bool,
    repair_paths: SnapshotPaths | None = None,
    captured_lines: list[bytes] | None = None,
) -> list[dict[str, Any]] | None:
    try:
        descriptor = _open_regular_at(date_fd, "manifest.jsonl", os.O_RDONLY)
    except FileNotFoundError:
        if missing_ok:
            return None
        raise
    try:
        with os.fdopen(descriptor, "rb") as source:
            descriptor = -1
            return _parse_manifest_stream(
                source,
                expected_date=expected_date,
                repair_paths=repair_paths,
                captured_lines=captured_lines,
            )
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _parse_manifest_stream(
    source: BinaryIO,
    *,
    expected_date: str,
    repair_paths: SnapshotPaths | None = None,
    captured_lines: list[bytes] | None = None,
) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    logical_keys: set[tuple[str, str, str]] = set()
    raw_paths: dict[str, tuple[str, str, str]] = {}
    normalized_paths: dict[str, tuple[str, str, str]] = {}
    total_bytes = 0
    while True:
        line = source.readline(MAX_MANIFEST_LINE_BYTES + 1)
        if not line:
            break
        total_bytes += len(line)
        if total_bytes > MAX_MANIFEST_BYTES:
            raise VisualBaseballCacheIntegrityError(
                "Visual Baseball manifest exceeds total byte limit"
            )
        if len(line) > MAX_MANIFEST_LINE_BYTES:
            raise VisualBaseballCacheIntegrityError(
                "Visual Baseball manifest line exceeds byte limit"
            )
        if not line.strip():
            raise VisualBaseballCacheIntegrityError(
                "Visual Baseball manifest contains a blank row"
            )
        if len(records) >= MAX_MANIFEST_ROWS:
            raise VisualBaseballCacheIntegrityError(
                "Visual Baseball manifest exceeds maximum rows"
            )
        if captured_lines is not None:
            captured_lines.append(line)
        try:
            record = json.loads(
                line.decode("utf-8"), object_pairs_hook=_unique_manifest_object
            )
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise VisualBaseballCacheIntegrityError(
                "Visual Baseball manifest is not valid UTF-8 JSONL"
            ) from error
        record = _validate_manifest_record(record, expected_date=expected_date)
        logical_key = (
            record["game_date"],
            record["phase"],
            record["safe_game_key"],
        )
        collisions = []
        if logical_key in logical_keys:
            collisions.append(logical_key)
        if record["raw_path"] in raw_paths:
            collisions.append(raw_paths[record["raw_path"]])
        if record["normalized_path"] in normalized_paths:
            collisions.append(normalized_paths[record["normalized_path"]])
        if collisions and not _is_repairable_target_duplicate(
            record,
            logical_key,
            collisions,
            repair_paths,
        ):
            raise VisualBaseballCacheIntegrityError(
                "Visual Baseball manifest contains a duplicate logical snapshot/path row"
            )
        logical_keys.add(logical_key)
        raw_paths[record["raw_path"]] = logical_key
        normalized_paths[record["normalized_path"]] = logical_key
        records.append(record)
    if not records:
        raise VisualBaseballCacheIntegrityError(
            "Visual Baseball manifest must contain at least one row"
        )
    return records


def _is_repairable_target_duplicate(
    record: dict[str, Any],
    logical_key: tuple[str, str, str],
    collisions: list[tuple[str, str, str]],
    repair_paths: SnapshotPaths | None,
) -> bool:
    if repair_paths is None:
        return False
    repair_key = (
        repair_paths.manifest_path.parent.name,
        repair_paths.raw_path.parent.parent.name,
        repair_paths.raw_path.stem,
    )
    return (
        logical_key == repair_key
        and all(collision == repair_key for collision in collisions)
        and record["raw_path"] == str(repair_paths.raw_path)
        and record["normalized_path"] == str(repair_paths.normalized_path)
    )


def _unique_manifest_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise VisualBaseballCacheIntegrityError(
                f"Visual Baseball manifest contains duplicate JSON key: {key}"
            )
        result[key] = value
    return result


def _validate_manifest_record(record: Any, *, expected_date: str) -> dict[str, Any]:
    if not isinstance(record, dict) or set(record) != _MANIFEST_FIELDS:
        raise VisualBaseballCacheIntegrityError(
            "Visual Baseball manifest row has invalid fields"
        )
    for field in (
        "game_date",
        "phase",
        "game_key",
        "safe_game_key",
        "fetched_at",
        "source_url",
        "raw_path",
        "normalized_path",
    ):
        value = record[field]
        if not isinstance(value, str) or not value or len(value) > MAX_MANIFEST_TEXT:
            raise VisualBaseballCacheIntegrityError(
                f"Visual Baseball manifest {field} is invalid"
            )
    if record["game_date"] != expected_date:
        raise VisualBaseballCacheIntegrityError(
            "Visual Baseball manifest game date disagrees with its directory"
        )
    try:
        datetime.strptime(record["game_date"], "%Y-%m-%d")
        fetched_at = datetime.fromisoformat(record["fetched_at"])
    except ValueError as error:
        raise VisualBaseballCacheIntegrityError(
            "Visual Baseball manifest date/timestamp is invalid"
        ) from error
    if fetched_at.tzinfo is None or fetched_at.utcoffset() is None:
        raise VisualBaseballCacheIntegrityError(
            "Visual Baseball manifest fetched_at must include an offset"
        )
    if record["safe_game_key"] != VisualBaseballCache.safe_game_key(record["game_key"]):
        raise VisualBaseballCacheIntegrityError(
            "Visual Baseball manifest safe game key is inconsistent"
        )
    lineup_version = record["lineup_version"]
    if lineup_version is not None and (
        not isinstance(lineup_version, str)
        or not lineup_version
        or len(lineup_version) > MAX_MANIFEST_TEXT
    ):
        raise VisualBaseballCacheIntegrityError(
            "Visual Baseball manifest lineup_version is invalid"
        )
    if type(record["row_count"]) is not int or record["row_count"] < 0:
        raise VisualBaseballCacheIntegrityError(
            "Visual Baseball manifest row_count is invalid"
        )
    for field in ("raw_sha256", "normalized_sha256"):
        if not isinstance(record[field], str) or not re.fullmatch(r"[0-9a-f]{64}", record[field]):
            raise VisualBaseballCacheIntegrityError(
                f"Visual Baseball manifest {field} is invalid"
            )
    raw_path = Path(record["raw_path"])
    normalized_path = Path(record["normalized_path"])
    if (
        raw_path.name != f'{record["safe_game_key"]}.json'
        or raw_path.parent.name != "raw"
        or raw_path.parent.parent.name != record["phase"]
        or normalized_path.name != f'{record["safe_game_key"]}.jsonl'
        or normalized_path.parent.name != "normalized"
        or normalized_path.parent.parent.name != record["phase"]
    ):
        raise VisualBaseballCacheIntegrityError(
            "Visual Baseball manifest snapshot paths are inconsistent"
        )
    return record


def _manifest_records_for_paths(
    records: list[dict[str, Any]], paths: SnapshotPaths
) -> list[dict[str, Any]]:
    return [
        record
        for record in records
        if record.get("raw_path") == str(paths.raw_path)
        and record.get("normalized_path") == str(paths.normalized_path)
    ]


def _manifest_bytes_with_replacement(
    records: list[dict[str, Any]],
    paths: SnapshotPaths,
    replacement: dict[str, Any],
) -> bytes:
    result: list[dict[str, Any]] = []
    replaced = False
    for record in records:
        matches = (
            record.get("raw_path") == str(paths.raw_path)
            and record.get("normalized_path") == str(paths.normalized_path)
        )
        if matches:
            if not replaced:
                result.append(replacement)
                replaced = True
            continue
        result.append(record)
    if not replaced:
        result.append(replacement)
    return _serialize_manifest_records(
        result, expected_date=paths.manifest_path.parent.name
    )


def _serialize_manifest_records(
    records: list[dict[str, Any]],
    *,
    expected_date: str,
) -> bytes:
    data = "".join(
        json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
        for record in records
    ).encode("utf-8")
    _parse_manifest_stream(io.BytesIO(data), expected_date=expected_date)
    return data


def _verified_snapshot_bytes(
    raw_fd: int,
    normalized_fd: int,
    raw_leaf: str,
    normalized_leaf: str,
    record: dict[str, Any],
) -> bytes:
    try:
        raw_bytes = _read_bytes_at(raw_fd, raw_leaf, "raw snapshot")
        normalized_bytes = _read_bytes_at(
            normalized_fd, normalized_leaf, "normalized snapshot"
        )
    except FileNotFoundError as error:
        raise VisualBaseballCacheIntegrityError(
            "Visual Baseball manifest claims missing snapshot files"
        ) from error
    for field, content in (
        ("raw_sha256", raw_bytes),
        ("normalized_sha256", normalized_bytes),
    ):
        expected = record.get(field)
        if (
            not isinstance(expected, str)
            or not re.fullmatch(r"[0-9a-f]{64}", expected)
            or hashlib.sha256(content).hexdigest() != expected
        ):
            raise VisualBaseballCacheIntegrityError(
                f"Visual Baseball snapshot {field} mismatch"
            )
    row_count = record.get("row_count")
    if type(row_count) is not int or row_count < 0:
        raise VisualBaseballCacheIntegrityError(
            "Visual Baseball manifest row count is invalid"
        )
    if len([line for line in normalized_bytes.splitlines() if line.strip()]) != row_count:
        raise VisualBaseballCacheIntegrityError(
            "Visual Baseball normalized row count mismatch"
        )
    _verify_raw_identity(raw_bytes, record)
    _verify_normalized_identity(normalized_bytes, record)
    return raw_bytes


def _verify_raw_identity(raw_bytes: bytes, record: dict[str, Any]) -> None:
    try:
        envelope = json.loads(
            raw_bytes.decode("utf-8"), object_pairs_hook=_unique_snapshot_object
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise VisualBaseballCacheIntegrityError(
            "Visual Baseball raw snapshot is not valid UTF-8 JSON"
        ) from error
    if not isinstance(envelope, dict) or not isinstance(envelope.get("metadata"), dict):
        raise VisualBaseballCacheIntegrityError(
            "Visual Baseball raw snapshot metadata is invalid"
        )
    metadata = envelope["metadata"]
    for snapshot_field, manifest_field in (
        ("game_date", "game_date"),
        ("phase", "phase"),
        ("game_key", "game_key"),
        ("safe_game_key", "safe_game_key"),
        ("fetched_at", "fetched_at"),
        ("source_url", "source_url"),
        ("lineup_version", "lineup_version"),
    ):
        if metadata.get(snapshot_field) != record[manifest_field]:
            raise VisualBaseballCacheIntegrityError(
                "Visual Baseball raw snapshot identity disagrees with its manifest"
            )


def _verify_normalized_identity(
    normalized_bytes: bytes, record: dict[str, Any]
) -> None:
    expected = {
        "snapshot_date": record["game_date"],
        "snapshot_phase": record["phase"],
        "game_key": record["game_key"],
        "fetched_at": record["fetched_at"],
        "source_url": record["source_url"],
        "lineup_version": record["lineup_version"],
    }
    for line in normalized_bytes.splitlines():
        if not line.strip():
            raise VisualBaseballCacheIntegrityError(
                "Visual Baseball normalized snapshot contains a blank row"
            )
        try:
            row = json.loads(
                line.decode("utf-8"), object_pairs_hook=_unique_snapshot_object
            )
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise VisualBaseballCacheIntegrityError(
                "Visual Baseball normalized snapshot is not valid UTF-8 JSONL"
            ) from error
        if not isinstance(row, dict) or any(
            row.get(field) != value for field, value in expected.items()
        ):
            raise VisualBaseballCacheIntegrityError(
                "Visual Baseball normalized snapshot identity disagrees with its manifest"
            )


def _unique_snapshot_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise VisualBaseballCacheIntegrityError(
                f"Visual Baseball snapshot contains duplicate JSON key: {key}"
            )
        result[key] = value
    return result


def _required_fd(descriptor: int | None) -> int:
    if descriptor is None:
        raise VisualBaseballCacheIntegrityError("required cache directory is not open")
    return descriptor


def _is_regular_fd(descriptor: int) -> bool:
    return stat.S_ISREG(os.fstat(descriptor).st_mode)


def _open_regular_at(directory_fd: int, leaf: str, flags: int) -> int:
    _validate_component(leaf, "cache file name")
    secure_flags = flags | os.O_NOFOLLOW | os.O_NONBLOCK
    if hasattr(os, "O_CLOEXEC"):
        secure_flags |= os.O_CLOEXEC
    try:
        descriptor = os.open(leaf, secure_flags, dir_fd=directory_fd)
    except FileNotFoundError:
        raise
    except OSError as error:
        raise VisualBaseballCacheIntegrityError(
            f"Visual Baseball cache leaf is not a safe regular file: {leaf}"
        ) from error
    try:
        if not _is_regular_fd(descriptor):
            raise VisualBaseballCacheIntegrityError(
                f"Visual Baseball cache leaf is not a regular file: {leaf}"
            )
    except Exception:
        os.close(descriptor)
        raise
    return descriptor


def _read_bytes_at(directory_fd: int, leaf: str, label: str) -> bytes:
    descriptor = _open_regular_at(directory_fd, leaf, os.O_RDONLY)
    try:
        with os.fdopen(descriptor, "rb") as source:
            descriptor = -1
            return source.read()
    except OSError as error:
        raise VisualBaseballCacheIntegrityError(f"{label} could not be read") from error
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _read_optional_bytes_at(directory_fd: int, leaf: str, label: str) -> bytes | None:
    try:
        return _read_bytes_at(directory_fd, leaf, label)
    except FileNotFoundError:
        return None


def _entry_exists_at(directory_fd: int, leaf: str) -> bool:
    _validate_component(leaf, "cache file name")
    try:
        os.stat(leaf, dir_fd=directory_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    except OSError as error:
        raise VisualBaseballCacheIntegrityError(
            f"Visual Baseball cache leaf cannot be inspected safely: {leaf}"
        ) from error
    return True


def _write_temp(directory_fd: int, destination_leaf: str, data: bytes) -> str:
    _validate_component(destination_leaf, "cache destination name")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    for _ in range(32):
        token = secrets.token_hex(16)
        if not re.fullmatch(r"[A-Za-z0-9-]{1,64}", token):
            raise VisualBaseballCacheIntegrityError("temporary file token is unsafe")
        temp_leaf = f".{destination_leaf}.{token}.tmp"
        _validate_component(temp_leaf, "temporary cache file name")
        try:
            descriptor = os.open(
                temp_leaf, flags, 0o600, dir_fd=directory_fd
            )
        except FileExistsError:
            continue
        except OSError as error:
            raise VisualBaseballCacheIntegrityError(
                "temporary cache file could not be created safely"
            ) from error
        try:
            with os.fdopen(descriptor, "wb") as target:
                descriptor = -1
                target.write(data)
                target.flush()
                os.fsync(target.fileno())
        except Exception:
            if descriptor >= 0:
                os.close(descriptor)
            _remove_if_file(directory_fd, temp_leaf)
            raise
        return temp_leaf
    raise VisualBaseballCacheIntegrityError(
        "temporary cache file collision limit exceeded"
    )


def _replace_at(directory_fd: int, source_leaf: str, destination_leaf: str) -> None:
    _validate_component(source_leaf, "temporary cache file name")
    _validate_component(destination_leaf, "cache destination name")
    os.replace(
        source_leaf,
        destination_leaf,
        src_dir_fd=directory_fd,
        dst_dir_fd=directory_fd,
    )


def _replace_with_bytes(
    directory_fd: int,
    destination_leaf: str,
    data: bytes | None,
) -> None:
    if data is None:
        _remove_published_file(directory_fd, destination_leaf)
        return
    temp_leaf = _write_temp(directory_fd, destination_leaf, data)
    try:
        _replace_at(directory_fd, temp_leaf, destination_leaf)
        temp_leaf = ""
        _fsync_fd(directory_fd)
    finally:
        if temp_leaf:
            _remove_if_file(directory_fd, temp_leaf)


def _remove_published_file(directory_fd: int, leaf: str) -> None:
    _validate_component(leaf, "cache file name")
    try:
        os.unlink(leaf, dir_fd=directory_fd)
    except FileNotFoundError:
        return
    except OSError as error:
        raise VisualBaseballCacheIntegrityError(
            f"Visual Baseball cache leaf could not be removed safely: {leaf}"
        ) from error
    _fsync_fd(directory_fd)


def _fsync_fd(descriptor: int) -> None:
    try:
        os.fsync(descriptor)
    except OSError as error:
        raise VisualBaseballCacheDurabilityError(
            "descriptor-relative directory fsync failed"
        ) from error


def _remove_if_file(directory_fd: int, leaf: str) -> None:
    _validate_component(leaf, "cache file name")
    try:
        os.unlink(leaf, dir_fd=directory_fd)
    except FileNotFoundError:
        pass


def _load_payload(path: Path) -> dict[str, Any] | list[dict[str, Any]]:
    return json.loads(path.read_text(encoding="utf-8"))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Cache Visual Baseball snapshots by date.")
    parser.add_argument("--root", default="cache/visualbaseball", help="cache root directory")

    subparsers = parser.add_subparsers(dest="command", required=True)

    save = subparsers.add_parser("save", help="save a raw and normalized snapshot")
    save.add_argument("--date", required=True, help="game date, e.g. 2026-06-25")
    save.add_argument("--phase", required=True, help="prelineup, confirmed, final, postgame_refetch")
    save.add_argument("--game-key", required=True, help="human-readable game key, e.g. SSG @ KT")
    save.add_argument("--payload", required=True, type=Path, help="JSON payload file to cache")
    save.add_argument("--fetched-at", help="ISO timestamp of the Visual Baseball fetch")
    save.add_argument("--source-url", default="https://visualbaseball.com/")
    save.add_argument("--lineup-version")
    save.add_argument("--overwrite", action="store_true")

    show = subparsers.add_parser("show", help="show snapshot metadata")
    show.add_argument("--date", required=True)
    show.add_argument("--phase", required=True)
    show.add_argument("--game-key", required=True)

    manifest = subparsers.add_parser("manifest", help="print manifest records for a date")
    manifest.add_argument("--date", required=True)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    cache = VisualBaseballCache(args.root)

    if args.command == "save":
        paths = cache.save_snapshot(
            game_date=args.date,
            phase=args.phase,
            game_key=args.game_key,
            payload=_load_payload(args.payload),
            fetched_at=args.fetched_at,
            source_url=args.source_url,
            lineup_version=args.lineup_version,
            overwrite=args.overwrite,
        )
        print(json.dumps({k: str(v) for k, v in paths.__dict__.items()}, ensure_ascii=False))
        return 0

    if args.command == "show":
        snapshot = cache.load_snapshot(game_date=args.date, phase=args.phase, game_key=args.game_key)
        print(json.dumps(snapshot["metadata"], ensure_ascii=False, indent=2, sort_keys=True))
        return 0

    if args.command == "manifest":
        print(json.dumps(cache.manifest_records(game_date=args.date), ensure_ascii=False, indent=2))
        return 0

    parser.error(f"unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
