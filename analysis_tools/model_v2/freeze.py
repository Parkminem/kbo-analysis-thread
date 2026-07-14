"""Immutable snapshot support for the approved KBO V1 rulebook."""

from dataclasses import dataclass
import errno
import hashlib
import json
import os
from pathlib import Path
import stat


_SCHEMA_VERSION = "1.0"
_METADATA_FIELDS = frozenset(
    {"schema_version", "source_commit", "sha256", "byte_length"}
)


@dataclass(frozen=True)
class FreezeRecord:
    """The provenance recorded for an immutable V1 snapshot."""

    source_commit: str
    sha256: str
    byte_length: int
    schema_version: str = _SCHEMA_VERSION

    def to_dict(self) -> dict[str, str | int]:
        return {
            "schema_version": self.schema_version,
            "source_commit": self.source_commit,
            "sha256": self.sha256,
            "byte_length": self.byte_length,
        }

    @classmethod
    def from_dict(cls, metadata: object) -> "FreezeRecord":
        if not isinstance(metadata, dict) or set(metadata) != _METADATA_FIELDS:
            raise ValueError("freeze metadata must contain only the required fields")

        schema_version = metadata["schema_version"]
        source_commit = metadata["source_commit"]
        sha256 = metadata["sha256"]
        byte_length = metadata["byte_length"]
        if (
            not isinstance(schema_version, str)
            or not isinstance(source_commit, str)
            or not isinstance(sha256, str)
            or isinstance(byte_length, bool)
            or not isinstance(byte_length, int)
        ):
            raise ValueError("freeze metadata fields have invalid types")
        return cls(
            schema_version=schema_version,
            source_commit=source_commit,
            sha256=sha256,
            byte_length=byte_length,
        )


@dataclass(frozen=True)
class _OwnedPath:
    path: Path
    device: int
    inode: int


def freeze_v1(
    source: Path,
    snapshot: Path,
    metadata: Path,
    source_commit: str,
) -> FreezeRecord:
    """Freeze a V1 source file, or return the matching immutable freeze record."""

    source = Path(source)
    snapshot = Path(snapshot)
    metadata = Path(metadata)
    _validate_inputs(source, snapshot, metadata, source_commit)
    source_fd, source_owner, source_bytes = _open_source(source)
    try:
        _reject_existing_path_aliases(source, snapshot, metadata)
        expected = FreezeRecord(
            source_commit=source_commit,
            sha256=hashlib.sha256(source_bytes).hexdigest(),
            byte_length=len(source_bytes),
        )
        snapshot_exists = _path_exists(snapshot)
        metadata_exists = _path_exists(metadata)

        if snapshot_exists or metadata_exists:
            if not (snapshot_exists and metadata_exists):
                raise FileExistsError(
                    "partial V1 freeze exists; manual recovery is required"
                )
            snapshot_fd, snapshot_owner = _open_regular(snapshot)
            try:
                metadata_fd, metadata_owner = _open_regular(metadata)
            except BaseException:
                os.close(snapshot_fd)
                raise
            try:
                record, snapshot_bytes, metadata_bytes = _read_existing_record(snapshot_fd, metadata_fd)
                if record != expected:
                    raise FileExistsError("existing V1 freeze conflicts with the requested freeze")
                _verify_existing_identities(source, source_owner, snapshot_owner, metadata_owner)
                source_version = _require_stable_bytes(source_fd, source_owner, source_bytes)
                snapshot_version = _require_stable_bytes(snapshot_fd, snapshot_owner, snapshot_bytes)
                metadata_version = _require_stable_bytes(metadata_fd, metadata_owner, metadata_bytes)
                _aggregate_versions(
                    (source_fd, source_owner, source_version),
                    (snapshot_fd, snapshot_owner, snapshot_version),
                    (metadata_fd, metadata_owner, metadata_version),
                )
                return expected
            finally:
                os.close(metadata_fd)
                os.close(snapshot_fd)

        _publish_new_freeze(snapshot, metadata, source, source_fd, source_owner, source_bytes, expected)
        return expected
    finally:
        os.close(source_fd)


def _validate_inputs(
    source: Path, snapshot: Path, metadata: Path, source_commit: str
) -> None:
    if not isinstance(source_commit, str) or not source_commit.strip():
        raise ValueError("source_commit must not be blank")
    resolved_paths = [path.resolve(strict=False) for path in (source, snapshot, metadata)]
    if len(set(resolved_paths)) != len(resolved_paths):
        raise ValueError("source, snapshot, and metadata must be distinct paths")

def _reject_existing_path_aliases(*paths: Path) -> None:
    for index, first in enumerate(paths):
        for second in paths[index + 1 :]:
            if not first.exists() or not second.exists():
                continue
            try:
                aliases = first.samefile(second)
            except OSError as error:
                raise ValueError("could not verify distinct freeze paths") from error
            if aliases:
                raise ValueError("source, snapshot, and metadata must be distinct paths")


def _path_exists(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def _open_source(source: Path) -> tuple[int, _OwnedPath, bytes]:
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(source, flags)
    try:
        file_stat = os.fstat(fd)
        if not stat.S_ISREG(file_stat.st_mode):
            raise ValueError("source must be a regular file")
        owner = _OwnedPath(source, file_stat.st_dev, file_stat.st_ino)
        return fd, owner, _read_all(fd)
    except BaseException:
        os.close(fd)
        raise


def _open_regular(path: Path) -> tuple[int, _OwnedPath]:
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags)
    try:
        file_stat = os.fstat(fd)
        if not stat.S_ISREG(file_stat.st_mode):
            raise FileExistsError("existing freeze outputs must be regular files")
        return fd, _OwnedPath(path, file_stat.st_dev, file_stat.st_ino)
    except BaseException:
        os.close(fd)
        raise


def _publish_new_freeze(
    snapshot: Path,
    metadata: Path,
    source: Path,
    source_fd: int,
    source_owner: _OwnedPath,
    source_bytes: bytes,
    record: FreezeRecord,
) -> None:
    snapshot.parent.mkdir(parents=True, exist_ok=True)
    metadata.parent.mkdir(parents=True, exist_ok=True)
    metadata_bytes = _metadata_bytes(record)
    snapshot_owner = _create_exclusive(snapshot, source_bytes)
    metadata_owner = _create_exclusive(metadata, metadata_bytes)
    _verify_published_outputs(
        snapshot,
        snapshot_owner,
        source_bytes,
        metadata,
        metadata_owner,
        metadata_bytes,
        source_owner,
    )
    _verify_source_path(source, source_owner, snapshot_owner, metadata_owner)
    snapshot_fd, final_snapshot_owner = _open_regular(snapshot)
    try:
        metadata_fd, final_metadata_owner = _open_regular(metadata)
    except BaseException:
        os.close(snapshot_fd)
        raise
    try:
        source_version = _require_stable_bytes(source_fd, source_owner, source_bytes)
        snapshot_version = _require_stable_bytes(snapshot_fd, final_snapshot_owner, source_bytes)
        metadata_version = _require_stable_bytes(metadata_fd, final_metadata_owner, metadata_bytes)
        _aggregate_versions(
            (source_fd, source_owner, source_version),
            (snapshot_fd, final_snapshot_owner, snapshot_version),
            (metadata_fd, final_metadata_owner, metadata_version),
        )
    finally:
        os.close(metadata_fd)
        os.close(snapshot_fd)
    _fsync_output_parents(snapshot, metadata)
    _verify_published_outputs(
        snapshot,
        snapshot_owner,
        source_bytes,
        metadata,
        metadata_owner,
        metadata_bytes,
        source_owner,
    )
    _verify_source_path(source, source_owner, snapshot_owner, metadata_owner)
    # Final paths are intentionally never unlinked after publication starts.
    # A failed publication can leave a partial pair for manual recovery.


def _create_exclusive(path: Path, data: bytes) -> _OwnedPath:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags, 0o644)
    try:
        file_stat = os.fstat(fd)
        owner = _OwnedPath(path, file_stat.st_dev, file_stat.st_ino)
        _write_all(fd, data)
        os.fsync(fd)
        return owner
    finally:
        os.close(fd)


def _write_all(fd: int, data: bytes) -> None:
    remaining = memoryview(data)
    while remaining:
        written = os.write(fd, remaining)
        if written <= 0:
            raise OSError("could not write freeze output")
        remaining = remaining[written:]


def _read_all(fd: int) -> bytes:
    chunks = []
    while True:
        chunk = os.read(fd, 65_536)
        if not chunk:
            break
        chunks.append(chunk)
    return b"".join(chunks)


def _read_all_at(fd: int) -> bytes:
    os.lseek(fd, 0, os.SEEK_SET)
    return _read_all(fd)


def _stat_signature(file_stat: os.stat_result) -> tuple[int, int, int, int, int, int]:
    return (
        file_stat.st_dev, file_stat.st_ino, file_stat.st_mode,
        file_stat.st_size, file_stat.st_mtime_ns, file_stat.st_ctime_ns,
    )


def _require_stable_bytes(fd: int, owner: _OwnedPath, expected: bytes) -> tuple[int, int, int, int, int, int]:
    before = os.fstat(fd)
    actual = _read_all_at(fd)
    after = os.fstat(fd)
    if (
        actual != expected
        or _stat_signature(before) != _stat_signature(after)
        or (after.st_dev, after.st_ino) != (owner.device, owner.inode)
    ):
        raise FileExistsError("freeze input changed while it was verified")
    return _stat_signature(after)


def _aggregate_versions(*entries: tuple[int, _OwnedPath, tuple[int, int, int, int, int, int]]) -> None:
    """The final descriptor/path version check is freeze validation's linearization point."""
    for fd, owner, version in entries:
        try:
            path_stat = owner.path.lstat()
        except OSError as error:
            raise FileExistsError("freeze path changed during final validation") from error
        if _stat_signature(os.fstat(fd)) != version or _stat_signature(path_stat) != version:
            raise FileExistsError("freeze path changed during final validation")


def _verify_published_outputs(
    snapshot: Path,
    snapshot_owner: _OwnedPath,
    source_bytes: bytes,
    metadata: Path,
    metadata_owner: _OwnedPath,
    metadata_bytes: bytes,
    source_owner: _OwnedPath,
) -> None:
    snapshot_stat = _assert_owned(snapshot_owner)
    metadata_stat = _assert_owned(metadata_owner)
    if (snapshot_stat.st_dev, snapshot_stat.st_ino) == (
        metadata_stat.st_dev,
        metadata_stat.st_ino,
    ):
        raise FileExistsError("snapshot and metadata must be distinct files")
    if (snapshot_stat.st_dev, snapshot_stat.st_ino) == (
        source_owner.device,
        source_owner.inode,
    ) or (metadata_stat.st_dev, metadata_stat.st_ino) == (
        source_owner.device,
        source_owner.inode,
    ):
        raise FileExistsError("source, snapshot, and metadata must be distinct files")
    if _read_owned(snapshot, snapshot_owner) != source_bytes:
        raise FileExistsError("published snapshot bytes do not match the source")
    if _read_owned(metadata, metadata_owner) != metadata_bytes:
        raise FileExistsError("published metadata bytes do not match the record")


def _assert_owned(owner: _OwnedPath) -> os.stat_result:
    try:
        file_stat = owner.path.lstat()
    except OSError as error:
        raise FileExistsError("published output is no longer available") from error
    if (
        not stat.S_ISREG(file_stat.st_mode)
        or file_stat.st_dev != owner.device
        or file_stat.st_ino != owner.inode
    ):
        raise FileExistsError("published output was replaced")
    return file_stat


def _read_owned(path: Path, owner: _OwnedPath) -> bytes:
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags)
    try:
        file_stat = os.fstat(fd)
        if (file_stat.st_dev, file_stat.st_ino) != (owner.device, owner.inode):
            raise FileExistsError("published output was replaced")
        chunks = []
        while True:
            chunk = os.read(fd, 65_536)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _verify_existing_identities(
    source: Path,
    source_owner: _OwnedPath,
    snapshot_owner: _OwnedPath,
    metadata_owner: _OwnedPath,
) -> None:
    _assert_owned(snapshot_owner)
    _assert_owned(metadata_owner)
    if (snapshot_owner.device, snapshot_owner.inode) == (
        metadata_owner.device,
        metadata_owner.inode,
    ):
        raise FileExistsError("snapshot and metadata must be distinct files")
    _verify_source_path(source, source_owner, snapshot_owner, metadata_owner)


def _verify_source_path(
    source: Path,
    source_owner: _OwnedPath,
    snapshot_owner: _OwnedPath,
    metadata_owner: _OwnedPath,
) -> None:
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(source, flags)
    except OSError as error:
        raise FileExistsError("source path changed while the V1 freeze was published") from error
    try:
        file_stat = os.fstat(fd)
    finally:
        os.close(fd)
    if (
        not stat.S_ISREG(file_stat.st_mode)
        or (file_stat.st_dev, file_stat.st_ino)
        != (source_owner.device, source_owner.inode)
    ):
        raise FileExistsError("source path changed while the V1 freeze was published")
    source_identity = (source_owner.device, source_owner.inode)
    if source_identity in {
        (snapshot_owner.device, snapshot_owner.inode),
        (metadata_owner.device, metadata_owner.inode),
    }:
        raise FileExistsError("source, snapshot, and metadata must be distinct files")


def _fsync_output_parents(*outputs: Path) -> None:
    unsupported = {errno.EINVAL}
    for name in ("ENOTSUP", "EOPNOTSUPP"):
        value = getattr(errno, name, None)
        if value is not None:
            unsupported.add(value)
    parents = {output.parent.resolve() for output in outputs}
    for parent in parents:
        flags = os.O_RDONLY
        if hasattr(os, "O_DIRECTORY"):
            flags |= os.O_DIRECTORY
        fd = os.open(parent, flags)
        try:
            try:
                os.fsync(fd)
            except OSError as error:
                if error.errno not in unsupported:
                    raise
        finally:
            os.close(fd)


def _read_existing_record(snapshot_fd: int, metadata_fd: int) -> tuple[FreezeRecord, bytes, bytes]:
    try:
        metadata_bytes = _read_all_at(metadata_fd)
        record = FreezeRecord.from_dict(
            json.loads(
                metadata_bytes.decode("utf-8"), object_pairs_hook=_without_duplicates
            )
        )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
        raise FileExistsError("existing freeze metadata is invalid") from error
    if metadata_bytes != _metadata_bytes(record):
        raise FileExistsError("existing freeze metadata is not canonical")

    snapshot_bytes = _read_all_at(snapshot_fd)
    actual = FreezeRecord(
        source_commit=record.source_commit,
        sha256=hashlib.sha256(snapshot_bytes).hexdigest(),
        byte_length=len(snapshot_bytes),
        schema_version=record.schema_version,
    )
    if actual != record:
        raise FileExistsError("existing freeze metadata does not match snapshot bytes")
    return record, snapshot_bytes, metadata_bytes


def _without_duplicates(pairs: list[tuple[object, object]]) -> dict[object, object]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("freeze metadata contains duplicate keys")
        result[key] = value
    return result


def _metadata_bytes(record: FreezeRecord) -> bytes:
    return (
        json.dumps(record.to_dict(), ensure_ascii=True, sort_keys=True) + "\n"
    ).encode("utf-8")
