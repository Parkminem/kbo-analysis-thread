"""Descriptor-anchored filesystem primitives for canonical training publications."""

from __future__ import annotations

from contextlib import contextmanager
import errno
import fcntl
import hashlib
import os
from pathlib import Path
import stat
from typing import Iterator


class TrainingStoreError(ValueError):
    """A publication path violated the immutable store policy."""


_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0)
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def open_directory(path: str | os.PathLike[str], *, create: bool = False) -> int:
    """Open every absolute path component without following a symlink."""
    raw = os.path.abspath(os.fspath(path))
    # macOS exposes these fixed system aliases even when callers use tempfile.
    for alias, target in (("/var", "/private/var"), ("/tmp", "/private/tmp")):
        if raw == alias or raw.startswith(alias + os.sep):
            raw = target + raw[len(alias):]
            break
    absolute = Path(raw)
    descriptor = os.open(os.path.sep, _DIRECTORY_FLAGS)
    try:
        for component in absolute.parts[1:]:
            try:
                child = os.open(component, _DIRECTORY_FLAGS | _NOFOLLOW, dir_fd=descriptor)
            except FileNotFoundError:
                if not create:
                    raise TrainingStoreError(f"training directory does not exist: {absolute}") from None
                try:
                    os.mkdir(component, 0o700, dir_fd=descriptor)
                except FileExistsError:
                    pass
                child = os.open(component, _DIRECTORY_FLAGS | _NOFOLLOW, dir_fd=descriptor)
            except OSError as error:
                if error.errno in {errno.ELOOP, errno.ENOTDIR}:
                    raise TrainingStoreError("training path ancestry cannot contain a symlink") from error
                raise
            os.close(descriptor)
            descriptor = child
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def open_directory_at(parent_fd: int, name: str, *, create: bool = False) -> int:
    _name(name)
    if create:
        try:
            os.mkdir(name, 0o700, dir_fd=parent_fd)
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
def _publication_lock(root: str | os.PathLike[str], operation: int) -> Iterator[None]:
    root_fd = open_directory(root)
    descriptor = None
    try:
        try:
            descriptor = open_regular_at(root_fd, ".publication.lock", write=True)
        except FileNotFoundError:
            try:
                descriptor = open_regular_at(
                    root_fd, ".publication.lock", write=True, create_exclusive=True,
                )
            except FileExistsError:
                descriptor = open_regular_at(root_fd, ".publication.lock", write=True)
        fcntl.flock(descriptor, operation)
        verify_entry(root_fd, ".publication.lock", descriptor)
        yield
    finally:
        if descriptor is not None:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)
        os.close(root_fd)


def publication_lock(root: str | os.PathLike[str]) -> Iterator[None]:
    return _publication_lock(root, fcntl.LOCK_EX)


def publication_read_lock(root: str | os.PathLike[str]) -> Iterator[None]:
    return _publication_lock(root, fcntl.LOCK_SH)


def _name(value: str) -> None:
    if not value or value in {".", ".."} or os.sep in value:
        raise TrainingStoreError("training store entry name is invalid")


__all__ = [
    "TrainingStoreError", "hash_descriptor", "open_directory", "open_directory_at",
    "open_regular_at", "publication_lock", "publication_read_lock", "read_descriptor",
    "verify_entry",
]
