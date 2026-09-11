"""Bounded descriptor-relative reads for immutable model publications."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import stat
from typing import Callable, Mapping

from analysis_tools.model_v2.training_store import (
    TrainingStoreError,
    open_directory_at,
    open_root_handle,
)


class SecureReadError(ValueError):
    """A supposedly immutable input changed or violated the read policy."""


ReadHook = Callable[[str, Path, str], None]
FileLimit = Callable[[str], int]


@dataclass(frozen=True)
class TreeReadLimits:
    max_file_bytes: int
    max_total_bytes: int
    max_members: int
    max_depth: int

    def __post_init__(self) -> None:
        if min(
            self.max_file_bytes,
            self.max_total_bytes,
            self.max_members,
            self.max_depth,
        ) < 1:
            raise ValueError("secure tree limits must be positive")


@dataclass(frozen=True)
class PinnedTreeSnapshot:
    files: Mapping[str, bytes]
    directories: tuple[str, ...]
    total_bytes: int
    member_count: int
    root_identity: tuple[int, int, int, int, int, int, int]


@dataclass
class SecureReadBudget:
    """One cumulative retention budget shared by related secure reads."""

    max_total_bytes: int
    max_members: int
    used_bytes: int = 0
    used_members: int = 0

    def __post_init__(self) -> None:
        if self.max_total_bytes < 1 or self.max_members < 1:
            raise ValueError("secure read budget limits must be positive")
        if self.used_bytes < 0 or self.used_members < 0:
            raise ValueError("secure read budget usage cannot be negative")

    def reserve(self, *, byte_count: int, member_count: int, label: str) -> None:
        if byte_count < 0 or member_count < 0:
            raise ValueError("secure read budget reservation cannot be negative")
        next_bytes = self.used_bytes + byte_count
        next_members = self.used_members + member_count
        if next_bytes > self.max_total_bytes:
            raise SecureReadError(f"{label} aggregate byte budget exceeded")
        if next_members > self.max_members:
            raise SecureReadError(f"{label} aggregate member budget exceeded")
        self.used_bytes = next_bytes
        self.used_members = next_members


@dataclass(frozen=True)
class _EntryRecord:
    parent_fd: int
    name: str
    relative: str
    signature: tuple[int, int, int, int, int, int, int]
    directory_fd: int | None = None


def read_pinned_regular_file(
    path: str | os.PathLike[str],
    *,
    maximum: int,
    label: str,
    hook: ReadHook | None = None,
    budget: SecureReadBudget | None = None,
) -> bytes:
    """Read one bounded file while pinning its complete parent ancestry."""

    source = Path(path).absolute()
    data = read_optional_pinned_regular_file_at(
        source.parent,
        source.name,
        maximum=maximum,
        max_depth=0,
        label=label,
        hook=hook,
        budget=budget,
    )
    if data is None:
        raise SecureReadError(f"{label} member is unavailable")
    return data


def read_optional_pinned_regular_file_at(
    root: str | os.PathLike[str],
    relative: str,
    *,
    maximum: int,
    max_depth: int,
    label: str,
    hook: ReadHook | None = None,
    budget: SecureReadBudget | None = None,
) -> bytes | None:
    """Read an optional root-relative file without treating absence as unsafe."""

    if maximum < 1:
        raise ValueError("secure file read limit must be positive")
    if type(max_depth) is not int or isinstance(max_depth, bool) or max_depth < 0:
        raise ValueError("secure optional file depth limit must be nonnegative")
    parts = _safe_relative_parts(relative, label)
    if len(parts) - 1 > max_depth:
        raise SecureReadError(f"{label} exceeds directory depth limit")
    requested_root = Path(root).absolute()
    handle = None
    directory_records: list[_EntryRecord] = []
    descriptor = None
    try:
        handle = open_root_handle(requested_root)
        root_before = _signature(os.fstat(handle.root_fd))
        parent_fd = handle.root_fd
        prefix = ""
        for name in parts[:-1]:
            current = f"{prefix}/{name}" if prefix else name
            if budget is not None:
                budget.reserve(byte_count=0, member_count=1, label=label)
            metadata = _optional_lstat_at(parent_fd, name, label)
            if metadata is None:
                _call_hook(hook, "after_missing_entry", requested_root, current)
                _verify_missing_entry(parent_fd, name, label)
                _verify_optional_read_root(
                    handle,
                    root_before,
                    directory_records,
                    requested_root,
                    hook,
                    label,
                    missing_entry=(parent_fd, name),
                )
                return None
            if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
                raise SecureReadError(f"{label} ancestry must be real directories")
            _call_hook(hook, "after_lstat_directory", requested_root, current)
            child = open_directory_at(parent_fd, name)
            retained = False
            try:
                opened = os.fstat(child)
                if _signature(opened) != _signature(metadata):
                    raise SecureReadError(
                        f"{label} directory changed while being opened"
                    )
                directory_records.append(
                    _EntryRecord(
                        parent_fd,
                        name,
                        current,
                        _signature(opened),
                        child,
                    )
                )
                retained = True
            finally:
                if not retained:
                    os.close(child)
            parent_fd = child
            prefix = current

        name = parts[-1]
        if budget is not None:
            budget.reserve(byte_count=0, member_count=1, label=label)
        metadata = _optional_lstat_at(parent_fd, name, label)
        if metadata is None:
            _call_hook(hook, "after_missing_entry", requested_root, relative)
            _verify_missing_entry(parent_fd, name, label)
            _verify_optional_read_root(
                handle,
                root_before,
                directory_records,
                requested_root,
                hook,
                label,
                missing_entry=(parent_fd, name),
            )
            return None
        _require_regular_metadata(metadata, label)
        _call_hook(hook, "after_lstat_file", requested_root, relative)
        descriptor = _open_regular_nonblocking(parent_fd, name, label)
        opened = os.fstat(descriptor)
        if _signature(opened) != _signature(metadata):
            raise SecureReadError(f"{label} changed while being opened")
        if opened.st_size > maximum:
            raise SecureReadError(f"{label} exceeds size limit")
        if budget is not None:
            budget.reserve(
                byte_count=opened.st_size,
                member_count=0,
                label=label,
            )
        data = _read_exact(descriptor, opened, maximum, label)
        _call_hook(hook, "after_read_file", requested_root, relative)
        _verify_open_file(parent_fd, name, descriptor, opened, label)
        _verify_optional_read_root(
            handle,
            root_before,
            directory_records,
            requested_root,
            hook,
            label,
        )
        return data
    except SecureReadError:
        raise
    except (OSError, TrainingStoreError) as error:
        raise SecureReadError(f"{label} cannot be read safely") from error
    finally:
        try:
            if descriptor is not None:
                os.close(descriptor)
        finally:
            for record in reversed(directory_records):
                if record.directory_fd is not None:
                    os.close(record.directory_fd)
            if handle is not None:
                handle.close()


def read_pinned_tree(
    root: str | os.PathLike[str],
    *,
    limits: TreeReadLimits,
    label: str,
    file_limit: FileLimit | None = None,
    hook: ReadHook | None = None,
    budget: SecureReadBudget | None = None,
) -> PinnedTreeSnapshot:
    """Capture one closed directory tree from a single pinned generation."""

    requested_root = Path(root).absolute()
    handle = None
    try:
        handle = open_root_handle(requested_root)
        snapshot = read_pinned_tree_descriptor(
            handle.root_fd,
            requested_root,
            limits=limits,
            label=label,
            file_limit=file_limit,
            hook=hook,
            budget=budget,
        )
        handle.verify()
        return snapshot
    except SecureReadError:
        raise
    except (OSError, TrainingStoreError) as error:
        raise SecureReadError(f"{label} cannot be read safely") from error
    finally:
        if handle is not None:
            handle.close()


def read_pinned_tree_descriptor(
    directory_fd: int,
    root: str | os.PathLike[str],
    *,
    limits: TreeReadLimits,
    label: str,
    file_limit: FileLimit | None = None,
    hook: ReadHook | None = None,
    budget: SecureReadBudget | None = None,
) -> PinnedTreeSnapshot:
    """Capture a tree below a caller-owned, already-pinned directory fd."""

    requested_root = Path(root).absolute()
    directory_records: list[_EntryRecord] = []
    file_records: list[_EntryRecord] = []
    files: dict[str, bytes] = {}
    directories: list[str] = []
    state = {"members": 0, "bytes": 0}
    root_before = _signature(os.fstat(directory_fd))
    if not stat.S_ISDIR(root_before[2]):
        raise SecureReadError(f"{label} root must be a directory")
    try:
        _read_tree_directory(
            directory_fd,
            requested_root,
            prefix="",
            depth=0,
            limits=limits,
            label=label,
            file_limit=file_limit,
            hook=hook,
            budget=budget,
            state=state,
            files=files,
            directories=directories,
            directory_records=directory_records,
            file_records=file_records,
        )
        _call_hook(hook, "before_final_verify", requested_root, "")
        for record in file_records:
            _verify_named_signature(record, label)
        for record in reversed(directory_records):
            _verify_directory_record(record, label)
        if _signature(os.fstat(directory_fd)) != root_before:
            raise SecureReadError(f"{label} root changed while being read")
        return PinnedTreeSnapshot(
            files=dict(files),
            directories=tuple(directories),
            total_bytes=state["bytes"],
            member_count=state["members"],
            root_identity=root_before,
        )
    except SecureReadError:
        raise
    except (OSError, TrainingStoreError) as error:
        raise SecureReadError(f"{label} cannot be read safely") from error
    finally:
        for record in reversed(directory_records):
            if record.directory_fd is not None:
                os.close(record.directory_fd)


def _read_tree_directory(
    directory_fd: int,
    requested_root: Path,
    *,
    prefix: str,
    depth: int,
    limits: TreeReadLimits,
    label: str,
    file_limit: FileLimit | None,
    hook: ReadHook | None,
    budget: SecureReadBudget | None,
    state: dict[str, int],
    files: dict[str, bytes],
    directories: list[str],
    directory_records: list[_EntryRecord],
    file_records: list[_EntryRecord],
) -> None:
    names = []
    try:
        with os.scandir(directory_fd) as entries:
            for entry in entries:
                names.append(entry.name)
                if state["members"] + len(names) > limits.max_members:
                    raise SecureReadError(f"{label} exceeds member limit")
    except SecureReadError:
        raise
    except OSError as error:
        raise SecureReadError(f"{label} cannot be listed") from error
    names.sort()
    _call_hook(hook, "after_list_directory", requested_root, prefix)
    for name in names:
        if name in {"", ".", ".."} or os.sep in name:
            raise SecureReadError(f"{label} path is invalid")
        relative = f"{prefix}/{name}" if prefix else name
        state["members"] += 1
        if state["members"] > limits.max_members:
            raise SecureReadError(f"{label} exceeds member limit")
        metadata = _lstat_at(directory_fd, name, label)
        if budget is not None:
            budget.reserve(byte_count=0, member_count=1, label=label)
        if stat.S_ISLNK(metadata.st_mode):
            raise SecureReadError(f"{label} contains a symlink")
        if stat.S_ISDIR(metadata.st_mode):
            child_depth = depth + 1
            if child_depth > limits.max_depth:
                raise SecureReadError(f"{label} exceeds directory depth limit")
            _call_hook(hook, "after_lstat_directory", requested_root, relative)
            child = open_directory_at(directory_fd, name)
            retained = False
            try:
                opened = os.fstat(child)
                if _signature(opened) != _signature(metadata):
                    raise SecureReadError(
                        f"{label} directory changed while being opened"
                    )
                record = _EntryRecord(
                    directory_fd,
                    name,
                    relative,
                    _signature(opened),
                    child,
                )
                directory_records.append(record)
                retained = True
            finally:
                if not retained:
                    os.close(child)
            directories.append(relative)
            _read_tree_directory(
                child,
                requested_root,
                prefix=relative,
                depth=child_depth,
                limits=limits,
                label=label,
                file_limit=file_limit,
                hook=hook,
                budget=budget,
                state=state,
                files=files,
                directories=directories,
                directory_records=directory_records,
                file_records=file_records,
            )
            continue
        _require_regular_metadata(metadata, label)
        _call_hook(hook, "after_lstat_file", requested_root, relative)
        descriptor = None
        try:
            descriptor = _open_regular_nonblocking(directory_fd, name, label)
            opened = os.fstat(descriptor)
            if _signature(opened) != _signature(metadata):
                raise SecureReadError(f"{label} file changed while being opened")
            maximum = limits.max_file_bytes
            if file_limit is not None:
                maximum = min(maximum, int(file_limit(relative)))
            if maximum < 1:
                raise SecureReadError(f"{label} file limit is invalid")
            if opened.st_size > maximum:
                raise SecureReadError(f"{label} member exceeds size limit")
            if state["bytes"] + opened.st_size > limits.max_total_bytes:
                raise SecureReadError(f"{label} exceeds aggregate size limit")
            if budget is not None:
                budget.reserve(
                    byte_count=opened.st_size,
                    member_count=0,
                    label=label,
                )
            data = _read_exact(descriptor, opened, maximum, label)
            _call_hook(hook, "after_read_file", requested_root, relative)
            _verify_open_file(directory_fd, name, descriptor, opened, label)
            state["bytes"] += len(data)
            files[relative] = data
            file_records.append(
                _EntryRecord(
                    directory_fd,
                    name,
                    relative,
                    _signature(opened),
                )
            )
        finally:
            if descriptor is not None:
                os.close(descriptor)


def _read_exact(
    descriptor: int,
    opened: os.stat_result,
    maximum: int,
    label: str,
) -> bytes:
    if opened.st_size > maximum:
        raise SecureReadError(f"{label} exceeds size limit")
    chunks = []
    offset = 0
    while offset < opened.st_size:
        chunk = os.pread(
            descriptor,
            min(1024 * 1024, opened.st_size - offset),
            offset,
        )
        if not chunk:
            raise SecureReadError(f"{label} changed during bounded read")
        chunks.append(chunk)
        offset += len(chunk)
        if offset > maximum:
            raise SecureReadError(f"{label} exceeds size limit")
    if os.pread(descriptor, 1, opened.st_size):
        raise SecureReadError(f"{label} changed during bounded read")
    return b"".join(chunks)


def _open_regular_nonblocking(parent_fd: int, name: str, label: str) -> int:
    flags = (
        os.O_RDONLY
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        descriptor = os.open(name, flags, dir_fd=parent_fd)
    except OSError as error:
        raise SecureReadError(f"{label} cannot be opened safely") from error
    try:
        _require_regular_metadata(os.fstat(descriptor), label)
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _verify_open_file(parent_fd, name, descriptor, opened, label) -> None:
    after = os.fstat(descriptor)
    if _signature(after) != _signature(opened):
        raise SecureReadError(f"{label} changed while being read")
    current = _lstat_at(parent_fd, name, label)
    if _signature(current) != _signature(opened):
        raise SecureReadError(f"{label} changed while being read")


def _verify_named_signature(record: _EntryRecord, label: str) -> None:
    current = _lstat_at(record.parent_fd, record.name, label)
    if _signature(current) != record.signature:
        raise SecureReadError(f"{label} changed after member read")


def _verify_directory_record(record: _EntryRecord, label: str) -> None:
    assert record.directory_fd is not None
    opened = os.fstat(record.directory_fd)
    current = _lstat_at(record.parent_fd, record.name, label)
    if (
        _signature(opened) != record.signature
        or _signature(current) != record.signature
    ):
        raise SecureReadError(f"{label} directory changed while being read")


def _verify_optional_read_root(
    handle,
    root_before,
    directory_records,
    requested_root,
    hook,
    label,
    missing_entry=None,
) -> None:
    _call_hook(hook, "before_final_verify", requested_root, "")
    if missing_entry is not None:
        _verify_missing_entry(*missing_entry, label)
    for record in reversed(directory_records):
        _verify_directory_record(record, label)
    if _signature(os.fstat(handle.root_fd)) != root_before:
        raise SecureReadError(f"{label} root changed while being read")
    handle.verify()


def _verify_missing_entry(parent_fd: int, name: str, label: str) -> None:
    try:
        os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    except OSError as error:
        raise SecureReadError(f"{label} absence cannot be verified") from error
    raise SecureReadError(f"{label} changed while absence was verified")


def _safe_relative_parts(relative: str, label: str) -> tuple[str, ...]:
    if type(relative) is not str or not relative or "\\" in relative:
        raise SecureReadError(f"{label} path is invalid")
    posix = PurePosixPath(relative)
    windows = PureWindowsPath(relative)
    if (
        posix.is_absolute()
        or windows.is_absolute()
        or posix.as_posix() != relative
        or not posix.parts
        or any(part in {"", ".", ".."} for part in posix.parts)
    ):
        raise SecureReadError(f"{label} path is invalid")
    return posix.parts


def _require_regular_metadata(metadata: os.stat_result, label: str) -> None:
    if not stat.S_ISREG(metadata.st_mode):
        raise SecureReadError(f"{label} member must be a regular file")
    if metadata.st_nlink != 1:
        raise SecureReadError(f"{label} member hardlink count is invalid")
    if metadata.st_uid != os.geteuid() or metadata.st_mode & 0o022:
        raise SecureReadError(f"{label} member ownership or mode is invalid")


def _lstat_at(parent_fd: int, name: str, label: str) -> os.stat_result:
    try:
        return os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except OSError as error:
        raise SecureReadError(f"{label} member is unavailable") from error


def _optional_lstat_at(
    parent_fd: int, name: str, label: str
) -> os.stat_result | None:
    try:
        return os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise SecureReadError(f"{label} member is unavailable") from error


def _signature(value: os.stat_result) -> tuple[int, int, int, int, int, int, int]:
    return (
        value.st_dev,
        value.st_ino,
        value.st_mode,
        value.st_nlink,
        value.st_size,
        value.st_mtime_ns,
        value.st_ctime_ns,
    )


def _call_hook(
    hook: ReadHook | None,
    stage: str,
    root: Path,
    relative: str,
) -> None:
    if hook is not None:
        hook(stage, root, relative)


__all__ = [
    "PinnedTreeSnapshot",
    "SecureReadBudget",
    "SecureReadError",
    "TreeReadLimits",
    "read_optional_pinned_regular_file_at",
    "read_pinned_regular_file",
    "read_pinned_tree",
    "read_pinned_tree_descriptor",
]
