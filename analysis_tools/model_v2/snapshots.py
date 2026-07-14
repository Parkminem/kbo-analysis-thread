"""Content-addressed immutable storage for game artifacts."""

from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import secrets
import stat
import time
from typing import TypeAlias

from pydantic import ValidationError

from analysis_tools.model_v2.schemas import (
    AuditArtifact,
    PostgameArtifact,
    PregameArtifact,
)


GameArtifact: TypeAlias = PregameArtifact | PostgameArtifact | AuditArtifact
ArtifactType: TypeAlias = type[PregameArtifact] | type[PostgameArtifact] | type[AuditArtifact]

KST = timezone(timedelta(hours=9))
_KIND_TYPES: dict[str, ArtifactType] = {
    "pregame": PregameArtifact,
    "postgame": PostgameArtifact,
    "audits": AuditArtifact,
}
_MANIFEST_FIELDS = frozenset(
    {
        "kind",
        "game_id",
        "game_date",
        "path",
        "revision",
        "correction",
        "original_revision",
        "source_hashes",
        "stored_at",
    }
)
_SHA_PREFIX = "sha256:"


@dataclass(frozen=True)
class StoredArtifact:
    """The immutable identity and location of a stored game artifact."""

    kind: str
    game_id: str
    game_date: date
    path: Path
    revision: str
    correction: bool
    original_revision: str | None
    source_hashes: tuple[str, ...]
    stored_at: datetime


class ArtifactStore:
    """Publish canonical game artifacts without replacing existing bytes.

    Artifact files live below ``data/<kind>/YYYY-MM-DD``. One append-only,
    canonical JSONL manifest per kind lives at ``manifests/<kind>.jsonl``.
    """

    def __init__(
        self,
        root: str | os.PathLike[str],
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.root = Path(os.path.abspath(os.fspath(root)))
        self._clock = clock or (lambda: datetime.now(KST))

    def write(
        self,
        kind: str,
        artifact: GameArtifact,
        correction: bool = False,
    ) -> StoredArtifact:
        """Publish an artifact or return its matching immutable record."""

        artifact_type = _artifact_type(kind)
        if type(artifact) is not artifact_type:
            raise TypeError(f"{kind} requires {artifact_type.__name__}")
        if type(correction) is not bool:
            raise TypeError("correction must be a bool")

        _validate_segment(artifact.game_id, "game_id")
        game_date = _artifact_date(kind, artifact)
        artifact_bytes = _canonical_bytes(artifact)
        revision = _revision(artifact_bytes)
        source_hashes = _source_hashes(artifact)
        stored_at = self._now()

        with ExitStack() as stack:
            root_fd = stack.enter_context(_closing_fd(_open_root(self.root)))
            data_fd = stack.enter_context(
                _closing_fd(_open_child_directory(root_fd, "data"))
            )
            kind_fd = stack.enter_context(
                _closing_fd(_open_child_directory(data_fd, kind))
            )
            date_name = game_date.isoformat()
            date_fd = stack.enter_context(
                _closing_fd(_open_child_directory(kind_fd, date_name))
            )

            canonical_name = f"{artifact.game_id}.json"
            canonical_path = self.root / "data" / kind / date_name / canonical_name
            if not correction:
                _publish_or_compare(date_fd, canonical_name, artifact_bytes)
                recorded_at = _ensure_manifest_record(
                    root_fd,
                    self.root,
                    kind=kind,
                    game_id=artifact.game_id,
                    game_date=game_date,
                    path=canonical_path,
                    revision=revision,
                    correction=False,
                    original_revision=None,
                    source_hashes=source_hashes,
                    stored_at=stored_at,
                )
                return StoredArtifact(
                    kind=kind,
                    game_id=artifact.game_id,
                    game_date=game_date,
                    path=canonical_path,
                    revision=revision,
                    correction=False,
                    original_revision=None,
                    source_hashes=source_hashes,
                    stored_at=recorded_at,
                )

            original_bytes = _read_regular_at(date_fd, canonical_name)
            original = _validate_canonical_artifact(
                original_bytes,
                artifact_type,
                artifact.game_id,
                game_date,
                kind,
            )
            original_revision = _revision(original_bytes)
            original_hashes = _source_hashes(original)
            original_stored_at = _ensure_manifest_record(
                root_fd,
                self.root,
                kind=kind,
                game_id=artifact.game_id,
                game_date=game_date,
                path=canonical_path,
                revision=original_revision,
                correction=False,
                original_revision=None,
                source_hashes=original_hashes,
                stored_at=stored_at,
            )

            if artifact_bytes == original_bytes:
                return StoredArtifact(
                    kind=kind,
                    game_id=artifact.game_id,
                    game_date=game_date,
                    path=canonical_path,
                    revision=original_revision,
                    correction=False,
                    original_revision=None,
                    source_hashes=original_hashes,
                    stored_at=original_stored_at,
                )

            correction_name = (
                f"{artifact.game_id}.rev-{revision[len(_SHA_PREFIX):][:12]}.json"
            )
            correction_path = canonical_path.with_name(correction_name)
            _publish_or_compare(date_fd, correction_name, artifact_bytes)
            correction_stored_at = _ensure_manifest_record(
                root_fd,
                self.root,
                kind=kind,
                game_id=artifact.game_id,
                game_date=game_date,
                path=correction_path,
                revision=revision,
                correction=True,
                original_revision=original_revision,
                source_hashes=source_hashes,
                stored_at=stored_at,
            )
            return StoredArtifact(
                kind=kind,
                game_id=artifact.game_id,
                game_date=game_date,
                path=correction_path,
                revision=revision,
                correction=True,
                original_revision=original_revision,
                source_hashes=source_hashes,
                stored_at=correction_stored_at,
            )

    def _now(self) -> datetime:
        value = self._clock()
        if (
            not isinstance(value, datetime)
            or value.tzinfo is None
            or value.utcoffset() is None
            or value.utcoffset() != timedelta(hours=9)
        ):
            raise ValueError("clock must return a timezone-aware KST datetime")
        return value


class _closing_fd:
    def __init__(self, fd: int) -> None:
        self.fd = fd

    def __enter__(self) -> int:
        return self.fd

    def __exit__(self, *_args: object) -> None:
        os.close(self.fd)


def _artifact_type(kind: str) -> ArtifactType:
    if type(kind) is not str or kind not in _KIND_TYPES:
        raise ValueError(f"unsupported artifact kind: {kind!r}")
    _validate_segment(kind, "kind")
    return _KIND_TYPES[kind]


def _artifact_date(kind: str, artifact: GameArtifact) -> date:
    if kind == "pregame":
        assert isinstance(artifact, PregameArtifact)
        return artifact.scheduled_first_pitch.date()

    prefix = artifact.game_id[:8]
    if len(prefix) != 8 or not prefix.isascii() or not prefix.isdigit():
        raise ValueError("postgame and audit game_id must start with YYYYMMDD")
    try:
        return datetime.strptime(prefix, "%Y%m%d").date()
    except ValueError as error:
        raise ValueError("game_id starts with an invalid YYYYMMDD date") from error


def _validate_segment(value: str, name: str) -> None:
    if (
        type(value) is not str
        or not value
        or value in {".", ".."}
        or "\x00" in value
        or "/" in value
        or "\\" in value
        or Path(value).name != value
    ):
        raise ValueError(f"unsafe {name} path segment")


def _canonical_bytes(artifact: GameArtifact) -> bytes:
    payload = artifact.model_dump(mode="json")
    return (
        json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n"
    ).encode("utf-8")


def _revision(data: bytes) -> str:
    return _SHA_PREFIX + hashlib.sha256(data).hexdigest()


def _source_hashes(artifact: GameArtifact) -> tuple[str, ...]:
    hashes: set[str] = set()
    if isinstance(artifact, PregameArtifact):
        hashes.add(artifact.baseball_input_hash)
        hashes.update(
            snapshot.sha256
            for snapshot in artifact.source_snapshots
            if snapshot.sha256 is not None
        )
        if (
            artifact.market_thresholds is not None
            and artifact.market_thresholds.source_hash is not None
        ):
            hashes.add(artifact.market_thresholds.source_hash)
    elif isinstance(artifact, PostgameArtifact):
        hashes.add(artifact.reference_stats_revision)
        hashes.update(
            snapshot.sha256
            for snapshot in artifact.source_snapshots
            if snapshot.sha256 is not None
        )
    else:
        hashes.update(
            (
                artifact.pregame_revision,
                artifact.postgame_revision,
                artifact.reference_stats_revision,
            )
        )
    return tuple(sorted(hashes))


def _directory_flags() -> int:
    flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        flags |= os.O_DIRECTORY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    return flags


def _open_root(root: Path) -> int:
    try:
        root.mkdir(parents=True, exist_ok=False)
    except FileExistsError:
        pass
    try:
        path_stat = root.lstat()
    except OSError as error:
        raise ValueError("artifact store root is unavailable") from error
    if not stat.S_ISDIR(path_stat.st_mode) or stat.S_ISLNK(path_stat.st_mode):
        raise ValueError("artifact store root must be a real directory")

    try:
        fd = os.open(root, _directory_flags())
    except OSError as error:
        raise ValueError("artifact store root cannot be opened safely") from error
    opened = os.fstat(fd)
    if (
        not stat.S_ISDIR(opened.st_mode)
        or (opened.st_dev, opened.st_ino) != (path_stat.st_dev, path_stat.st_ino)
    ):
        os.close(fd)
        raise ValueError("artifact store root changed while opening")
    return fd


def _open_child_directory(parent_fd: int, name: str) -> int:
    _validate_segment(name, "directory")
    created = False
    try:
        os.mkdir(name, 0o755, dir_fd=parent_fd)
        created = True
    except FileExistsError:
        pass
    try:
        fd = os.open(name, _directory_flags(), dir_fd=parent_fd)
    except OSError as error:
        raise ValueError(f"store directory {name!r} cannot be opened safely") from error

    opened = os.fstat(fd)
    try:
        path_stat = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except OSError:
        os.close(fd)
        raise
    if (
        not stat.S_ISDIR(opened.st_mode)
        or stat.S_ISLNK(path_stat.st_mode)
        or (opened.st_dev, opened.st_ino) != (path_stat.st_dev, path_stat.st_ino)
    ):
        os.close(fd)
        raise ValueError(f"store directory {name!r} is unsafe")
    if created:
        _fsync_directory(parent_fd)
    return fd


def _publish_or_compare(directory_fd: int, final_name: str, data: bytes) -> bool:
    _validate_segment(final_name, "artifact filename")
    temp_name = f".artifact-tmp-{os.getpid()}-{secrets.token_hex(16)}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    published = False
    try:
        temp_fd = os.open(temp_name, flags, 0o644, dir_fd=directory_fd)
        try:
            temp_stat = os.fstat(temp_fd)
            if not stat.S_ISREG(temp_stat.st_mode) or temp_stat.st_nlink != 1:
                raise FileExistsError("private artifact temp path is unsafe")
            _write_all(temp_fd, data)
            os.fsync(temp_fd)
        finally:
            os.close(temp_fd)

        try:
            os.link(
                temp_name,
                final_name,
                src_dir_fd=directory_fd,
                dst_dir_fd=directory_fd,
                follow_symlinks=False,
            )
            published = True
        except FileExistsError:
            pass
    finally:
        try:
            os.unlink(temp_name, dir_fd=directory_fd)
        except FileNotFoundError:
            pass

    if published:
        _fsync_directory(directory_fd)
    existing = _read_regular_at(directory_fd, final_name)
    if existing != data:
        raise FileExistsError("existing immutable artifact has different bytes")
    return published


def _read_regular_at(directory_fd: int, name: str) -> bytes:
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(name, flags, dir_fd=directory_fd)
    except FileNotFoundError:
        raise
    except OSError as error:
        raise FileExistsError("artifact target cannot be opened safely") from error
    try:
        before = _wait_for_single_link(fd)
        if not stat.S_ISREG(before.st_mode):
            raise FileExistsError("artifact target must be a regular file")
        data = _read_all_at(fd)
        after = os.fstat(fd)
        try:
            path_stat = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        except OSError as error:
            raise FileExistsError("artifact target changed while reading") from error
        if (
            _stat_signature(before) != _stat_signature(after)
            or _stat_signature(after) != _stat_signature(path_stat)
            or after.st_nlink != 1
        ):
            raise FileExistsError("artifact target changed while reading")
        return data
    finally:
        os.close(fd)


def _wait_for_single_link(fd: int) -> os.stat_result:
    for _ in range(100):
        file_stat = os.fstat(fd)
        if file_stat.st_nlink == 1:
            return file_stat
        time.sleep(0.001)
    raise FileExistsError("artifact target has a hard-link alias")


def _validate_canonical_artifact(
    data: bytes,
    artifact_type: ArtifactType,
    game_id: str,
    game_date: date,
    kind: str,
) -> GameArtifact:
    try:
        artifact = artifact_type.model_validate_json(data)
    except (ValidationError, ValueError) as error:
        raise FileExistsError("existing canonical artifact is invalid") from error
    if (
        type(artifact) is not artifact_type
        or artifact.game_id != game_id
        or _canonical_bytes(artifact) != data
    ):
        raise FileExistsError("existing artifact bytes are not exact canonical JSON")
    try:
        actual_date = _artifact_date(kind, artifact)
    except ValueError as error:
        raise FileExistsError("existing artifact has an invalid storage date") from error
    if actual_date != game_date:
        raise FileExistsError("existing artifact belongs under a different date")
    return artifact


def _ensure_manifest_record(
    root_fd: int,
    root: Path,
    *,
    kind: str,
    game_id: str,
    game_date: date,
    path: Path,
    revision: str,
    correction: bool,
    original_revision: str | None,
    source_hashes: tuple[str, ...],
    stored_at: datetime,
) -> datetime:
    manifests_fd = _open_child_directory(root_fd, "manifests")
    try:
        manifest_fd, created = _open_manifest(manifests_fd, f"{kind}.jsonl")
        try:
            fcntl.flock(manifest_fd, fcntl.LOCK_EX)
            _validate_manifest_file(manifest_fd)
            rows = _parse_manifest(_read_all_at(manifest_fd), kind)
            relative_path = path.relative_to(root).as_posix()
            desired = {
                "kind": kind,
                "game_id": game_id,
                "game_date": game_date.isoformat(),
                "path": relative_path,
                "revision": revision,
                "correction": correction,
                "original_revision": original_revision,
                "source_hashes": list(source_hashes),
                "stored_at": stored_at.isoformat(),
            }
            desired_identity = _without_stored_at(desired)
            for row in rows:
                same_path = row["path"] == relative_path
                same_revision = row["revision"] == revision
                if same_path or same_revision:
                    if (
                        same_path
                        and same_revision
                        and _without_stored_at(row) == desired_identity
                    ):
                        return datetime.fromisoformat(row["stored_at"])
                    raise FileExistsError("manifest contains a conflicting record")

            encoded = _manifest_bytes(desired)
            os.lseek(manifest_fd, 0, os.SEEK_END)
            _write_all(manifest_fd, encoded)
            os.fsync(manifest_fd)
            _fsync_directory(manifests_fd)
            return stored_at
        finally:
            try:
                fcntl.flock(manifest_fd, fcntl.LOCK_UN)
            finally:
                os.close(manifest_fd)
    finally:
        os.close(manifests_fd)


def _open_manifest(directory_fd: int, name: str) -> tuple[int, bool]:
    _validate_segment(name, "manifest filename")
    base_flags = os.O_RDWR | os.O_APPEND
    if hasattr(os, "O_NOFOLLOW"):
        base_flags |= os.O_NOFOLLOW
    for _ in range(3):
        try:
            return os.open(name, base_flags, dir_fd=directory_fd), False
        except FileNotFoundError:
            try:
                fd = os.open(
                    name,
                    base_flags | os.O_CREAT | os.O_EXCL,
                    0o644,
                    dir_fd=directory_fd,
                )
                _fsync_directory(directory_fd)
                return fd, True
            except FileExistsError:
                continue
        except OSError as error:
            raise ValueError("manifest cannot be opened safely") from error
    raise FileExistsError("manifest path changed while opening")


def _validate_manifest_file(fd: int) -> None:
    file_stat = os.fstat(fd)
    if not stat.S_ISREG(file_stat.st_mode) or file_stat.st_nlink != 1:
        raise ValueError("manifest must be an unaliased regular file")


def _parse_manifest(data: bytes, expected_kind: str) -> list[dict[str, object]]:
    if not data:
        return []
    if not data.endswith(b"\n"):
        raise ValueError("manifest must end with a complete JSONL record")

    rows: list[dict[str, object]] = []
    paths: set[str] = set()
    revisions: set[str] = set()
    for raw_line in data.splitlines(keepends=True):
        try:
            row = json.loads(
                raw_line.decode("utf-8"), object_pairs_hook=_without_duplicates
            )
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
            raise ValueError("manifest contains malformed JSON") from error
        _validate_manifest_row(row, expected_kind)
        if _manifest_bytes(row) != raw_line:
            raise ValueError("manifest record is not canonical JSON")
        path = row["path"]
        revision = row["revision"]
        assert isinstance(path, str)
        assert isinstance(revision, str)
        if path in paths or revision in revisions:
            raise FileExistsError("manifest contains duplicate conflicting records")
        paths.add(path)
        revisions.add(revision)
        rows.append(row)
    return rows


def _validate_manifest_row(row: object, expected_kind: str) -> None:
    if not isinstance(row, dict) or set(row) != _MANIFEST_FIELDS:
        raise ValueError("manifest record fields are invalid")
    kind = row["kind"]
    game_id = row["game_id"]
    game_date = row["game_date"]
    path = row["path"]
    revision = row["revision"]
    correction = row["correction"]
    original_revision = row["original_revision"]
    source_hashes = row["source_hashes"]
    stored_at = row["stored_at"]

    if kind != expected_kind or kind not in _KIND_TYPES:
        raise ValueError("manifest kind is invalid")
    _validate_segment(game_id, "manifest game_id")
    if type(game_date) is not str:
        raise ValueError("manifest game_date is invalid")
    try:
        parsed_date = date.fromisoformat(game_date)
    except ValueError as error:
        raise ValueError("manifest game_date is invalid") from error
    if parsed_date.isoformat() != game_date:
        raise ValueError("manifest game_date is not canonical")
    if not _is_revision(revision):
        raise ValueError("manifest revision is invalid")
    if type(correction) is not bool:
        raise ValueError("manifest correction flag is invalid")
    if correction:
        if not _is_revision(original_revision) or original_revision == revision:
            raise ValueError("correction manifest original revision is invalid")
        filename = f"{game_id}.rev-{revision[len(_SHA_PREFIX):][:12]}.json"
    else:
        if original_revision is not None:
            raise ValueError("canonical manifest cannot point to an original")
        filename = f"{game_id}.json"
    expected_path = f"data/{kind}/{game_date}/{filename}"
    if type(path) is not str or path != expected_path:
        raise ValueError("manifest path is invalid")
    if (
        type(source_hashes) is not list
        or any(not _is_revision(value) for value in source_hashes)
        or source_hashes != sorted(set(source_hashes))
    ):
        raise ValueError("manifest source hashes are invalid")
    if type(stored_at) is not str:
        raise ValueError("manifest stored_at is invalid")
    try:
        timestamp = datetime.fromisoformat(stored_at)
    except ValueError as error:
        raise ValueError("manifest stored_at is invalid") from error
    if timestamp.utcoffset() != timedelta(hours=9):
        raise ValueError("manifest stored_at must use KST")


def _is_revision(value: object) -> bool:
    if type(value) is not str or not value.startswith(_SHA_PREFIX):
        return False
    digest = value[len(_SHA_PREFIX) :]
    return len(digest) == 64 and all(character in "0123456789abcdef" for character in digest)


def _without_duplicates(pairs: list[tuple[object, object]]) -> dict[object, object]:
    result: dict[object, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("manifest contains duplicate JSON keys")
        result[key] = value
    return result


def _without_stored_at(row: dict[str, object]) -> dict[str, object]:
    return {key: value for key, value in row.items() if key != "stored_at"}


def _manifest_bytes(row: dict[object, object]) -> bytes:
    return (
        json.dumps(
            row,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n"
    ).encode("utf-8")


def _write_all(fd: int, data: bytes) -> None:
    remaining = memoryview(data)
    while remaining:
        written = os.write(fd, remaining)
        if written <= 0:
            raise OSError("could not write immutable store output")
        remaining = remaining[written:]


def _read_all_at(fd: int) -> bytes:
    os.lseek(fd, 0, os.SEEK_SET)
    chunks = []
    while True:
        chunk = os.read(fd, 65_536)
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)


def _stat_signature(file_stat: os.stat_result) -> tuple[int, int, int, int, int, int]:
    return (
        file_stat.st_dev,
        file_stat.st_ino,
        file_stat.st_mode,
        file_stat.st_size,
        file_stat.st_mtime_ns,
        file_stat.st_ctime_ns,
    )


def _fsync_directory(fd: int) -> None:
    unsupported = {errno.EINVAL}
    for name in ("ENOTSUP", "EOPNOTSUPP"):
        value = getattr(errno, name, None)
        if value is not None:
            unsupported.add(value)
    try:
        os.fsync(fd)
    except OSError as error:
        if error.errno not in unsupported:
            raise


__all__ = ["ArtifactStore", "StoredArtifact"]
