"""Immutable snapshot support for the approved KBO V1 rulebook."""

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path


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
        return expected

    snapshot.parent.mkdir(parents=True, exist_ok=True)
    metadata.parent.mkdir(parents=True, exist_ok=True)
    snapshot.write_bytes(source_bytes)
    metadata.write_text(
        json.dumps(expected.to_dict(), ensure_ascii=True, sort_keys=True) + "\n",
        encoding="utf-8",
    )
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


def _read_existing_record(snapshot: Path, metadata: Path) -> FreezeRecord:
    if not snapshot.is_file() or not metadata.is_file():
        raise FileExistsError("existing snapshot and metadata must be regular files")
    try:
        record = FreezeRecord.from_dict(json.loads(metadata.read_text(encoding="utf-8")))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
        raise FileExistsError("existing freeze metadata is invalid") from error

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
