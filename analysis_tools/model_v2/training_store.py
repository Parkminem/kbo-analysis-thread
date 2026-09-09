"""Descriptor-anchored filesystem primitives for canonical training publications."""

from __future__ import annotations

from contextlib import contextmanager
import errno
import fcntl
import hashlib
import os
from pathlib import Path
import stat
from typing import Iterable, Iterator


class TrainingStoreError(ValueError):
    """A publication path violated the immutable store policy."""


_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0)
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


class RootHandle:
    """A locked root directory anchored through every no-follow parent entry."""

    def __init__(
        self,
        path: Path,
        descriptors: list[int],
        links: list[tuple[int, str, int]],
    ):
        self.path = path
        self._descriptors = descriptors
        self._links = links
        self.root_fd = descriptors[-1]
        self.parent_fd = descriptors[-2]
        self.root_name = links[-1][1]

    def verify(self) -> None:
        for parent_fd, name, child_fd in self._links:
            opened = os.fstat(child_fd)
            try:
                current = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError as error:
                raise TrainingStoreError("training root changed during secured operation") from error
            if (
                not stat.S_ISDIR(current.st_mode)
                or (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino)
            ):
                raise TrainingStoreError("training root changed during secured operation")

    def close(self) -> None:
        for descriptor in reversed(self._descriptors):
            try:
                os.close(descriptor)
            except OSError:
                pass
        self._descriptors = []


def open_root_handle(path: str | os.PathLike[str], *, create: bool = False) -> RootHandle:
    absolute = _absolute_path(path)
    if len(absolute.parts) < 2:
        raise TrainingStoreError("training root cannot be the filesystem root")
    descriptors = [os.open(os.path.sep, _DIRECTORY_FLAGS)]
    links: list[tuple[int, str, int]] = []
    try:
        for component in absolute.parts[1:]:
            parent_fd = descriptors[-1]
            try:
                child = os.open(component, _DIRECTORY_FLAGS | _NOFOLLOW, dir_fd=parent_fd)
            except FileNotFoundError:
                if not create:
                    raise TrainingStoreError(f"training directory does not exist: {absolute}") from None
                try:
                    os.mkdir(component, 0o700, dir_fd=parent_fd)
                    os.fsync(parent_fd)
                except FileExistsError:
                    pass
                child = os.open(component, _DIRECTORY_FLAGS | _NOFOLLOW, dir_fd=parent_fd)
            except OSError as error:
                if error.errno in {errno.ELOOP, errno.ENOTDIR}:
                    raise TrainingStoreError("training path ancestry cannot contain a symlink") from error
                raise
            if not stat.S_ISDIR(os.fstat(child).st_mode):
                os.close(child)
                raise TrainingStoreError("training path component is not a directory")
            descriptors.append(child)
            links.append((parent_fd, component, child))
        handle = RootHandle(absolute, descriptors, links)
        handle.verify()
        return handle
    except BaseException:
        for descriptor in reversed(descriptors):
            os.close(descriptor)
        raise


def open_directory(path: str | os.PathLike[str], *, create: bool = False) -> int:
    """Open every absolute path component without following a symlink."""
    handle = open_root_handle(path, create=create)
    try:
        return os.dup(handle.root_fd)
    finally:
        handle.close()


def open_directory_at(parent_fd: int, name: str, *, create: bool = False) -> int:
    _name(name)
    if create:
        try:
            os.mkdir(name, 0o700, dir_fd=parent_fd)
            os.fsync(parent_fd)
        except FileExistsError:
            pass
    try:
        return os.open(name, _DIRECTORY_FLAGS | _NOFOLLOW, dir_fd=parent_fd)
    except OSError as error:
        if error.errno in {errno.ELOOP, errno.ENOTDIR}:
            raise TrainingStoreError(f"training directory must not be a symlink: {name}") from error
        raise


def open_regular_at(
    parent_fd: int,
    name: str,
    *,
    write: bool = False,
    create_exclusive: bool = False,
) -> int:
    _name(name)
    flags = (os.O_RDWR if write else os.O_RDONLY) | _NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    if create_exclusive:
        flags |= os.O_CREAT | os.O_EXCL
    try:
        descriptor = os.open(name, flags, 0o600, dir_fd=parent_fd)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise TrainingStoreError(f"training file must not be a symlink: {name}") from error
        raise
    try:
        validate_regular_descriptor(descriptor, name)
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def validate_regular_descriptor(descriptor: int, label: str) -> os.stat_result:
    info = os.fstat(descriptor)
    if not stat.S_ISREG(info.st_mode):
        raise TrainingStoreError(f"training {label} must be a regular file")
    if info.st_nlink != 1:
        raise TrainingStoreError(f"training {label} hardlink count is invalid")
    if info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise TrainingStoreError(f"training {label} ownership or mode is invalid")
    return info


def verify_entry(parent_fd: int, name: str, descriptor: int) -> None:
    _name(name)
    opened = os.fstat(descriptor)
    try:
        current = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError as error:
        raise TrainingStoreError(f"training file changed during secure read: {name}") from error
    if (
        not stat.S_ISREG(current.st_mode)
        or current.st_nlink != 1
        or (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino)
    ):
        raise TrainingStoreError(f"training file changed during secure read: {name}")


def hash_descriptor(descriptor: int) -> str:
    digest = hashlib.sha256()
    offset = 0
    while True:
        chunk = os.pread(descriptor, 1024 * 1024, offset)
        if not chunk:
            break
        digest.update(chunk)
        offset += len(chunk)
    return "sha256:" + digest.hexdigest()


def read_descriptor(descriptor: int, maximum: int) -> bytes:
    size = os.fstat(descriptor).st_size
    if size > maximum:
        raise TrainingStoreError("training file exceeds bounded read limit")
    data = os.pread(descriptor, size + 1, 0)
    if len(data) != size:
        raise TrainingStoreError("training file changed during bounded read")
    return data


@contextmanager
def _publication_lock(
    root: str | os.PathLike[str],
    operation: int,
    *,
    create: bool,
) -> Iterator[RootHandle]:
    handle = open_root_handle(root, create=create)
    try:
        fcntl.flock(handle.root_fd, operation)
        handle.verify()
        if operation == fcntl.LOCK_EX:
            try:
                os.unlink(".publication.lock", dir_fd=handle.root_fd)
                os.fsync(handle.root_fd)
            except FileNotFoundError:
                pass
            except IsADirectoryError as error:
                raise TrainingStoreError(
                    "obsolete publication lock entry must not be a directory"
                ) from error
        yield handle
        handle.verify()
    finally:
        fcntl.flock(handle.root_fd, fcntl.LOCK_UN)
        handle.close()


def publication_lock(
    root: str | os.PathLike[str], *, create: bool = False,
) -> Iterator[RootHandle]:
    return _publication_lock(root, fcntl.LOCK_EX, create=create)


def publication_read_lock(root: str | os.PathLike[str]) -> Iterator[RootHandle]:
    return _publication_lock(root, fcntl.LOCK_SH, create=False)


@contextmanager
def publication_locks(
    handles: Iterable[RootHandle],
) -> Iterator[tuple[RootHandle, ...]]:
    """Lock anchored publication roots in one process-wide deterministic order."""
    requested = tuple(handles)
    authorities: dict[tuple[int, int], RootHandle] = {}
    for handle in requested:
        handle.verify()
        info = os.fstat(handle.root_fd)
        authorities.setdefault((info.st_dev, info.st_ino), handle)
    ordered = tuple(authorities[key] for key in sorted(authorities))
    locked: list[RootHandle] = []
    try:
        for handle in ordered:
            fcntl.flock(handle.root_fd, fcntl.LOCK_EX)
            locked.append(handle)
        for handle in requested:
            handle.verify()
        yield requested
    finally:
        try:
            for handle in requested:
                handle.verify()
        finally:
            for handle in reversed(locked):
                fcntl.flock(handle.root_fd, fcntl.LOCK_UN)


def _absolute_path(path: str | os.PathLike[str]) -> Path:
    raw = os.path.abspath(os.fspath(path))
    # macOS exposes these fixed system aliases even when callers use tempfile.
    for alias, target in (("/var", "/private/var"), ("/tmp", "/private/tmp")):
        if raw == alias or raw.startswith(alias + os.sep):
            raw = target + raw[len(alias):]
            break
    return Path(raw)


def _name(value: str) -> None:
    if not value or value in {".", ".."} or os.sep in value:
        raise TrainingStoreError("training store entry name is invalid")


__all__ = [
    "RootHandle", "TrainingStoreError", "hash_descriptor", "open_directory",
    "open_directory_at", "open_regular_at", "open_root_handle", "publication_lock",
    "publication_locks", "publication_read_lock", "read_descriptor", "verify_entry",
]
