"""Immutable snapshot support for the approved KBO V1 rulebook."""

from dataclasses import dataclass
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

    source_bytes = source.read_bytes()
    expected = FreezeRecord(
        source_commit=source_commit,
        sha256=hashlib.sha256(source_bytes).hexdigest(),
        byte_length=len(source_bytes),
    )
    snapshot_exists = _path_exists(snapshot)
    metadata_exists = _path_exists(metadata)

    if snapshot_exists or metadata_exists:
        if not (snapshot_exists and metadata_exists):
            raise FileExistsError("snapshot and metadata must either both exist or neither")
        if _read_existing_record(snapshot, metadata) != expected:
            raise FileExistsError("existing V1 freeze conflicts with the requested freeze")
        if source.read_bytes() != source_bytes:
            raise FileExistsError("source changed while the V1 freeze was verified")
        return expected

    _publish_new_freeze(snapshot, metadata, source, source_bytes, expected)
    return expected


def _validate_inputs(
    source: Path, snapshot: Path, metadata: Path, source_commit: str
) -> None:
    if not isinstance(source_commit, str) or not source_commit.strip():
        raise ValueError("source_commit must not be blank")
    if not source.exists():
        raise FileNotFoundError(source)
    if not source.is_file():
        raise ValueError("source must be a regular file")

    resolved_paths = [path.resolve(strict=False) for path in (source, snapshot, metadata)]
    if len(set(resolved_paths)) != len(resolved_paths):
        raise ValueError("source, snapshot, and metadata must be distinct paths")

    _reject_existing_path_aliases(source, snapshot, metadata)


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


def _publish_new_freeze(
    snapshot: Path,
    metadata: Path,
    source: Path,
    source_bytes: bytes,
    record: FreezeRecord,
) -> None:
    snapshot.parent.mkdir(parents=True, exist_ok=True)
    metadata.parent.mkdir(parents=True, exist_ok=True)
    owned: list[_OwnedPath] = []
    metadata_bytes = _metadata_bytes(record)
    try:
        snapshot_owner = _create_exclusive(snapshot, source_bytes, owned)
        metadata_owner = _create_exclusive(metadata, metadata_bytes, owned)
        _verify_published_outputs(
            snapshot,
            snapshot_owner,
            source_bytes,
            metadata,
            metadata_owner,
            metadata_bytes,
        )
        if source.read_bytes() != source_bytes:
            raise FileExistsError("source changed while the V1 freeze was published")
        _verify_published_outputs(
            snapshot,
            snapshot_owner,
            source_bytes,
            metadata,
            metadata_owner,
            metadata_bytes,
        )
    except BaseException:
        _cleanup_owned(owned)
        raise


def _create_exclusive(path: Path, data: bytes, owned: list[_OwnedPath]) -> _OwnedPath:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags, 0o644)
    try:
        file_stat = os.fstat(fd)
        owner = _OwnedPath(path, file_stat.st_dev, file_stat.st_ino)
        owned.append(owner)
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


def _verify_published_outputs(
    snapshot: Path,
    snapshot_owner: _OwnedPath,
    source_bytes: bytes,
    metadata: Path,
    metadata_owner: _OwnedPath,
    metadata_bytes: bytes,
) -> None:
    snapshot_stat = _assert_owned(snapshot_owner)
    metadata_stat = _assert_owned(metadata_owner)
    if (snapshot_stat.st_dev, snapshot_stat.st_ino) == (
        metadata_stat.st_dev,
        metadata_stat.st_ino,
    ):
        raise FileExistsError("snapshot and metadata must be distinct files")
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


def _cleanup_owned(owned: list[_OwnedPath]) -> None:
    for owner in reversed(owned):
        try:
            file_stat = owner.path.lstat()
        except OSError:
            continue
        if (file_stat.st_dev, file_stat.st_ino) == (owner.device, owner.inode):
            try:
                os.unlink(owner.path)
            except OSError:
                pass


def _read_existing_record(snapshot: Path, metadata: Path) -> FreezeRecord:
    if not snapshot.is_file() or not metadata.is_file():
        raise FileExistsError("existing snapshot and metadata must be regular files")
    try:
        metadata_bytes = metadata.read_bytes()
        record = FreezeRecord.from_dict(
            json.loads(
                metadata_bytes.decode("utf-8"), object_pairs_hook=_without_duplicates
            )
        )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
        raise FileExistsError("existing freeze metadata is invalid") from error
    if metadata_bytes != _metadata_bytes(record):
        raise FileExistsError("existing freeze metadata is not canonical")

    snapshot_bytes = snapshot.read_bytes()
    actual = FreezeRecord(
        source_commit=record.source_commit,
        sha256=hashlib.sha256(snapshot_bytes).hexdigest(),
        byte_length=len(snapshot_bytes),
        schema_version=record.schema_version,
    )
    if actual != record:
        raise FileExistsError("existing freeze metadata does not match snapshot bytes")
    return record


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
