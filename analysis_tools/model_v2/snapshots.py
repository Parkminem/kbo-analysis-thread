"""Content-addressed immutable storage for game artifacts."""

from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
from typing import TypeAlias

from pydantic import ValidationError

from analysis_tools.model_v2.schemas import (
    AuditArtifact,
    PostgameArtifact,
    PregameArtifact,
)


GameArtifact: TypeAlias = PregameArtifact | PostgameArtifact | AuditArtifact
ArtifactType: TypeAlias = (
    type[PregameArtifact] | type[PostgameArtifact] | type[AuditArtifact]
)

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


@dataclass(frozen=True)
class _FileIdentity:
    device: int
    inode: int
    mode: int


@dataclass(frozen=True)
class _DirectoryBinding:
    fd: int
    path: Path
    identity: _FileIdentity


@dataclass(frozen=True)
class _DirectoryChain:
    root: _DirectoryBinding
    kind: _DirectoryBinding
    kind_name: str
    date: _DirectoryBinding
    date_name: str


@dataclass
class _ArtifactBinding:
    directory_fd: int
    name: str
    reader_fd: int
    writer_fd: int | None
    identity: _FileIdentity
    signature: tuple[int, int, int, int, int, int, int]
    data: bytes

    def validate(self, chain: _DirectoryChain) -> None:
        _verify_artifact_binding(chain, self)

    def close(self) -> None:
        try:
            os.close(self.reader_fd)
        finally:
            if self.writer_fd is not None:
                os.close(self.writer_fd)


@dataclass
class _ManifestBinding:
    root: _DirectoryBinding
    directory: _DirectoryBinding
    fd: int
    name: str
    identity: _FileIdentity

    def validate(self) -> None:
        _validate_root_directory(self.root)
        _validate_child_directory(self.root, "manifests", self.directory)
        _validate_manifest_file(
            self.fd,
            self.directory.fd,
            self.name,
            self.identity,
        )

    def read_rows(self, kind: str) -> list[dict[str, object]]:
        self.validate()
        before = os.fstat(self.fd)
        data = _read_all_at(self.fd)
        after = os.fstat(self.fd)
        self.validate()
        if _stat_signature(before) != _stat_signature(after):
            raise FileExistsError("manifest changed while it was read")
        return _parse_manifest(data, kind)

    def append_row(
        self,
        kind: str,
        row: dict[str, object],
        *,
        before_append: Callable[[], None],
    ) -> list[dict[str, object]]:
        _validate_manifest_row(row, kind)
        encoded = _manifest_bytes(row)
        self.validate()
        before_append()
        before = os.fstat(self.fd)
        os.lseek(self.fd, 0, os.SEEK_END)
        _write_all(self.fd, encoded)
        os.fsync(self.fd)
        after = os.fstat(self.fd)
        if (
            _identity(after) != self.identity
            or after.st_size != before.st_size + len(encoded)
        ):
            raise FileExistsError("manifest append did not retain descriptor identity")
        _fsync_directory(self.directory.fd)
        self.validate()
        rows = self.read_rows(kind)
        if not rows or rows[-1] != row:
            raise FileExistsError("manifest append could not be verified")
        return rows


class ArtifactStore:
    """Publish canonical game artifacts without replacing existing bytes.

    Artifact files live below ``<kind>/YYYY-MM-DD``. One append-only,
    canonical JSONL manifest per kind lives at ``manifests/<kind>.jsonl``.
    An interrupted direct write leaves its exclusive final path in place;
    automatic repair is allowed only when those bytes are already canonical.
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
        date_name = game_date.isoformat()

        with ExitStack() as stack:
            root = _open_root(self.root)
            stack.callback(os.close, root.fd)
            retained_artifacts: list[_ArtifactBinding] = []

            with _locked_manifest(root, kind) as manifest:
                rows = manifest.read_rows(kind)
                kind_directory = _open_child_directory(root, kind)
                stack.callback(os.close, kind_directory.fd)
                date_directory = _open_child_directory(kind_directory, date_name)
                stack.callback(os.close, date_directory.fd)
                chain = _DirectoryChain(
                    root=root,
                    kind=kind_directory,
                    kind_name=kind,
                    date=date_directory,
                    date_name=date_name,
                )
                _validate_directory_chain(chain)

                canonical_name = f"{artifact.game_id}.json"
                canonical_path = self.root / kind / date_name / canonical_name
                manifest_canonical = _preflight_canonical_record(
                    rows,
                    kind=kind,
                    game_id=artifact.game_id,
                    game_date=game_date,
                    canonical_path=canonical_path.relative_to(self.root).as_posix(),
                    requested_revision=revision,
                    correction=correction,
                )

                if not correction:
                    canonical = _open_or_create_artifact(
                        chain,
                        manifest,
                        canonical_name,
                        artifact_bytes,
                    )
                    retained_artifacts.append(canonical)
                    stack.callback(canonical.close)
                    recorded_at = _ensure_manifest_record(
                        manifest,
                        rows,
                        _manifest_row(
                            root=self.root,
                            kind=kind,
                            game_id=artifact.game_id,
                            game_date=game_date,
                            path=canonical_path,
                            revision=revision,
                            correction=False,
                            original_revision=None,
                            source_hashes=source_hashes,
                            stored_at=stored_at,
                        ),
                        before_append=lambda: _verify_transaction(
                            chain, manifest, canonical
                        ),
                    )
                    _verify_transaction(chain, manifest, canonical)
                    result = StoredArtifact(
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
                else:
                    _validate_directory_chain(chain)
                    manifest.validate()
                    original_binding = _open_existing_artifact(
                        chain, canonical_name
                    )
                    retained_artifacts.append(original_binding)
                    stack.callback(original_binding.close)
                    original_bytes = original_binding.data
                    original = _validate_canonical_artifact(
                        original_bytes,
                        artifact_type,
                        artifact.game_id,
                        game_date,
                        kind,
                    )
                    original_revision = _revision(original_bytes)
                    if (
                        manifest_canonical is not None
                        and manifest_canonical["revision"] != original_revision
                    ):
                        raise FileExistsError(
                            "canonical artifact revision conflicts with manifest"
                        )
                    original_hashes = _source_hashes(original)
                    original_stored_at = _ensure_manifest_record(
                        manifest,
                        rows,
                        _manifest_row(
                            root=self.root,
                            kind=kind,
                            game_id=artifact.game_id,
                            game_date=game_date,
                            path=canonical_path,
                            revision=original_revision,
                            correction=False,
                            original_revision=None,
                            source_hashes=original_hashes,
                            stored_at=stored_at,
                        ),
                        before_append=lambda: _verify_transaction(
                            chain, manifest, original_binding
                        ),
                    )
                    _verify_transaction(chain, manifest, original_binding)

                    if artifact_bytes == original_bytes:
                        result = StoredArtifact(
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
                    else:
                        correction_name = (
                            f"{artifact.game_id}.rev-"
                            f"{revision[len(_SHA_PREFIX):][:12]}.json"
                        )
                        correction_path = canonical_path.with_name(correction_name)
                        correction_binding = _open_or_create_artifact(
                            chain,
                            manifest,
                            correction_name,
                            artifact_bytes,
                        )
                        retained_artifacts.append(correction_binding)
                        stack.callback(correction_binding.close)
                        correction_stored_at = _ensure_manifest_record(
                            manifest,
                            rows,
                            _manifest_row(
                                root=self.root,
                                kind=kind,
                                game_id=artifact.game_id,
                                game_date=game_date,
                                path=correction_path,
                                revision=revision,
                                correction=True,
                                original_revision=original_revision,
                                source_hashes=source_hashes,
                                stored_at=stored_at,
                            ),
                            before_append=lambda: _verify_transaction(
                                chain,
                                manifest,
                                original_binding,
                                correction_binding,
                            ),
                        )
                        _verify_transaction(
                            chain,
                            manifest,
                            original_binding,
                            correction_binding,
                        )
                        result = StoredArtifact(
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

            _validate_directory_chain(chain)
            for retained in retained_artifacts:
                retained.validate(chain)
            return result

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


def _artifact_type(kind: str) -> ArtifactType:
    if type(kind) is not str or kind not in _KIND_TYPES:
        raise ValueError(f"unsupported artifact kind: {kind!r}")
    _validate_segment(kind, "kind")
    return _KIND_TYPES[kind]


def _artifact_date(kind: str, artifact: GameArtifact) -> date:
    if kind == "pregame":
        assert isinstance(artifact, PregameArtifact)
        return artifact.scheduled_first_pitch.date()
    return _game_id_date(artifact.game_id)


def _game_id_date(game_id: str) -> date:
    prefix = game_id[:8]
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


def _open_root(root: Path) -> _DirectoryBinding:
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
    try:
        opened = os.fstat(fd)
        if (
            not stat.S_ISDIR(opened.st_mode)
            or _identity(opened) != _identity(path_stat)
        ):
            raise ValueError("artifact store root changed while opening")
        return _DirectoryBinding(fd=fd, path=root, identity=_identity(opened))
    except BaseException:
        os.close(fd)
        raise


def _open_child_directory(
    parent: _DirectoryBinding,
    name: str,
) -> _DirectoryBinding:
    _validate_segment(name, "directory")
    created = False
    try:
        os.mkdir(name, 0o755, dir_fd=parent.fd)
        created = True
    except FileExistsError:
        pass
    try:
        fd = os.open(name, _directory_flags(), dir_fd=parent.fd)
    except OSError as error:
        raise ValueError(f"store directory {name!r} cannot be opened safely") from error
    try:
        opened = os.fstat(fd)
        path_stat = os.stat(name, dir_fd=parent.fd, follow_symlinks=False)
        if (
            not stat.S_ISDIR(opened.st_mode)
            or stat.S_ISLNK(path_stat.st_mode)
            or _identity(opened) != _identity(path_stat)
        ):
            raise ValueError(f"store directory {name!r} is unsafe")
        if created:
            _fsync_directory(parent.fd)
        return _DirectoryBinding(
            fd=fd,
            path=parent.path / name,
            identity=_identity(opened),
        )
    except BaseException:
        os.close(fd)
        raise


def _validate_root_directory(binding: _DirectoryBinding) -> None:
    try:
        descriptor_stat = os.fstat(binding.fd)
        path_stat = binding.path.lstat()
    except OSError as error:
        raise FileExistsError("artifact store root pathname changed") from error
    if (
        not stat.S_ISDIR(descriptor_stat.st_mode)
        or not stat.S_ISDIR(path_stat.st_mode)
        or stat.S_ISLNK(path_stat.st_mode)
        or _identity(descriptor_stat) != binding.identity
        or _identity(path_stat) != binding.identity
    ):
        raise FileExistsError("artifact store root pathname changed")


def _validate_child_directory(
    parent: _DirectoryBinding,
    name: str,
    child: _DirectoryBinding,
) -> None:
    try:
        descriptor_stat = os.fstat(child.fd)
        path_stat = os.stat(name, dir_fd=parent.fd, follow_symlinks=False)
    except OSError as error:
        raise FileExistsError(f"store directory {name!r} pathname changed") from error
    if (
        not stat.S_ISDIR(descriptor_stat.st_mode)
        or not stat.S_ISDIR(path_stat.st_mode)
        or stat.S_ISLNK(path_stat.st_mode)
        or _identity(descriptor_stat) != child.identity
        or _identity(path_stat) != child.identity
    ):
        raise FileExistsError(f"store directory {name!r} pathname changed")


def _validate_directory_chain(chain: _DirectoryChain) -> None:
    _validate_root_directory(chain.root)
    _validate_child_directory(chain.root, chain.kind_name, chain.kind)
    _validate_child_directory(chain.kind, chain.date_name, chain.date)


@contextmanager
def _locked_manifest(
    root: _DirectoryBinding,
    kind: str,
) -> Iterator[_ManifestBinding]:
    manifests = _open_child_directory(root, "manifests")
    manifest_fd: int | None = None
    locked = False
    binding: _ManifestBinding | None = None
    try:
        name = f"{kind}.jsonl"
        manifest_fd = _open_manifest(manifests.fd, name)
        fcntl.flock(manifest_fd, fcntl.LOCK_EX)
        locked = True
        file_stat = os.fstat(manifest_fd)
        binding = _ManifestBinding(
            root=root,
            directory=manifests,
            fd=manifest_fd,
            name=name,
            identity=_identity(file_stat),
        )
        binding.validate()
        yield binding
    finally:
        if manifest_fd is not None:
            try:
                if locked:
                    try:
                        assert binding is not None
                        binding.validate()
                    finally:
                        try:
                            fcntl.flock(manifest_fd, fcntl.LOCK_UN)
                        finally:
                            assert binding is not None
                            binding.validate()
            finally:
                os.close(manifest_fd)
        os.close(manifests.fd)


def _open_manifest(directory_fd: int, name: str) -> int:
    _validate_segment(name, "manifest filename")
    base_flags = os.O_RDWR | os.O_APPEND
    if hasattr(os, "O_NOFOLLOW"):
        base_flags |= os.O_NOFOLLOW
    for _ in range(3):
        try:
            return os.open(name, base_flags, dir_fd=directory_fd)
        except FileNotFoundError:
            try:
                fd = os.open(
                    name,
                    base_flags | os.O_CREAT | os.O_EXCL,
                    0o644,
                    dir_fd=directory_fd,
                )
                try:
                    _fsync_directory(directory_fd)
                    return fd
                except BaseException:
                    os.close(fd)
                    raise
            except FileExistsError:
                continue
        except OSError as error:
            raise ValueError("manifest cannot be opened safely") from error
    raise FileExistsError("manifest path changed while opening")


def _validate_manifest_file(
    fd: int,
    directory_fd: int,
    name: str,
    identity: _FileIdentity,
) -> None:
    try:
        descriptor_stat = os.fstat(fd)
        path_stat = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    except OSError as error:
        raise FileExistsError("manifest pathname changed") from error
    if (
        not stat.S_ISREG(descriptor_stat.st_mode)
        or not stat.S_ISREG(path_stat.st_mode)
        or descriptor_stat.st_nlink != 1
        or path_stat.st_nlink != 1
        or _identity(descriptor_stat) != identity
        or _identity(path_stat) != identity
    ):
        raise FileExistsError("manifest pathname no longer names the locked file")


def _open_or_create_artifact(
    chain: _DirectoryChain,
    manifest: _ManifestBinding,
    final_name: str,
    data: bytes,
) -> _ArtifactBinding:
    _validate_segment(final_name, "artifact filename")
    _validate_directory_chain(chain)
    manifest.validate()

    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        writer_fd = os.open(
            final_name,
            flags,
            0o644,
            dir_fd=chain.date.fd,
        )
    except FileExistsError:
        return _open_existing_artifact(chain, final_name, expected=data)
    except OSError as error:
        raise FileExistsError("artifact final cannot be created safely") from error

    reader_fd: int | None = None
    try:
        initial = os.fstat(writer_fd)
        if not stat.S_ISREG(initial.st_mode) or initial.st_nlink != 1:
            raise FileExistsError("new artifact final is not a private regular file")
        _write_all(writer_fd, data)
        os.fsync(writer_fd)
        written = os.fstat(writer_fd)
        if (
            not stat.S_ISREG(written.st_mode)
            or written.st_nlink != 1
            or written.st_size != len(data)
        ):
            raise FileExistsError("new artifact final changed while writing")

        _validate_directory_chain(chain)
        manifest.validate()
        _fsync_directory(chain.date.fd)
        reader_fd = _open_readonly_nofollow(chain.date.fd, final_name)
        binding = _make_artifact_binding(
            chain,
            final_name,
            reader_fd,
            writer_fd,
            data,
        )
        binding.validate(chain)
        return binding
    except BaseException:
        if reader_fd is not None:
            os.close(reader_fd)
        os.close(writer_fd)
        raise


def _open_existing_artifact(
    chain: _DirectoryChain,
    name: str,
    *,
    expected: bytes | None = None,
) -> _ArtifactBinding:
    _validate_segment(name, "artifact filename")
    _validate_directory_chain(chain)
    reader_fd = _open_readonly_nofollow(chain.date.fd, name)
    try:
        opened = os.fstat(reader_fd)
        if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1:
            raise FileExistsError("artifact target must be a single-link regular file")
        data = _read_stable_fd(reader_fd)
        if expected is not None and data != expected:
            raise FileExistsError("existing immutable artifact has different bytes")
        binding = _make_artifact_binding(
            chain,
            name,
            reader_fd,
            None,
            data,
        )
        os.fsync(reader_fd)
        _fsync_directory(chain.date.fd)
        binding.validate(chain)
        return binding
    except BaseException:
        os.close(reader_fd)
        raise


def _make_artifact_binding(
    chain: _DirectoryChain,
    name: str,
    reader_fd: int,
    writer_fd: int | None,
    data: bytes,
) -> _ArtifactBinding:
    reader_stat = os.fstat(reader_fd)
    try:
        path_stat = os.stat(
            name,
            dir_fd=chain.date.fd,
            follow_symlinks=False,
        )
    except OSError as error:
        raise FileExistsError("artifact final pathname changed") from error
    stats = [reader_stat, path_stat]
    if writer_fd is not None:
        stats.append(os.fstat(writer_fd))
    signature = _stat_signature(reader_stat)
    if (
        any(
            not stat.S_ISREG(file_stat.st_mode)
            or file_stat.st_nlink != 1
            or _stat_signature(file_stat) != signature
            for file_stat in stats
        )
        or _read_stable_fd(reader_fd) != data
    ):
        raise FileExistsError("artifact final is not bound to retained descriptors")
    return _ArtifactBinding(
        directory_fd=chain.date.fd,
        name=name,
        reader_fd=reader_fd,
        writer_fd=writer_fd,
        identity=_identity(reader_stat),
        signature=signature,
        data=data,
    )


def _verify_artifact_binding(
    chain: _DirectoryChain,
    binding: _ArtifactBinding,
) -> None:
    _validate_directory_chain(chain)
    if binding.directory_fd != chain.date.fd:
        raise FileExistsError("artifact final directory descriptor changed")
    try:
        path_stat = os.stat(
            binding.name,
            dir_fd=chain.date.fd,
            follow_symlinks=False,
        )
        stats = [os.fstat(binding.reader_fd), path_stat]
        if binding.writer_fd is not None:
            stats.append(os.fstat(binding.writer_fd))
    except OSError as error:
        raise FileExistsError("artifact final pathname changed") from error
    if (
        any(
            not stat.S_ISREG(file_stat.st_mode)
            or file_stat.st_nlink != 1
            or _identity(file_stat) != binding.identity
            or _stat_signature(file_stat) != binding.signature
            for file_stat in stats
        )
        or _read_stable_fd(binding.reader_fd) != binding.data
        or _stat_signature(os.fstat(binding.reader_fd)) != binding.signature
    ):
        raise FileExistsError("artifact final changed during transaction")
    _validate_directory_chain(chain)


def _verify_transaction(
    chain: _DirectoryChain,
    manifest: _ManifestBinding,
    *artifacts: _ArtifactBinding,
) -> None:
    _validate_directory_chain(chain)
    for artifact in artifacts:
        artifact.validate(chain)
    manifest.validate()
    _validate_directory_chain(chain)


def _open_readonly_nofollow(directory_fd: int, name: str) -> int:
    flags = os.O_RDONLY
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        return os.open(name, flags, dir_fd=directory_fd)
    except FileNotFoundError:
        raise
    except OSError as error:
        raise FileExistsError("artifact target cannot be opened safely") from error


def _read_stable_fd(fd: int) -> bytes:
    before = os.fstat(fd)
    data = _read_all_at(fd)
    after = os.fstat(fd)
    if _stat_signature(before) != _stat_signature(after):
        raise FileExistsError("file changed while its bytes were read")
    return data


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


def _manifest_row(
    *,
    root: Path,
    kind: str,
    game_id: str,
    game_date: date,
    path: Path,
    revision: str,
    correction: bool,
    original_revision: str | None,
    source_hashes: tuple[str, ...],
    stored_at: datetime,
) -> dict[str, object]:
    return {
        "kind": kind,
        "game_id": game_id,
        "game_date": game_date.isoformat(),
        "path": path.relative_to(root).as_posix(),
        "revision": revision,
        "correction": correction,
        "original_revision": original_revision,
        "source_hashes": list(source_hashes),
        "stored_at": stored_at.isoformat(),
    }


def _ensure_manifest_record(
    manifest: _ManifestBinding,
    rows: list[dict[str, object]],
    desired: dict[str, object],
    *,
    before_append: Callable[[], None],
) -> datetime:
    kind = desired["kind"]
    assert isinstance(kind, str)
    _validate_manifest_row(desired, kind)
    desired_identity = _without_stored_at(desired)
    for row in rows:
        same_path = row["path"] == desired["path"]
        same_revision = row["revision"] == desired["revision"]
        if same_path or same_revision:
            if (
                same_path
                and same_revision
                and _without_stored_at(row) == desired_identity
            ):
                stored_at = row["stored_at"]
                assert isinstance(stored_at, str)
                return datetime.fromisoformat(stored_at)
            raise FileExistsError("manifest contains a conflicting record")

    if desired["correction"]:
        game_key = (
            desired["kind"],
            desired["game_id"],
            desired["game_date"],
        )
        matching_original = any(
            not row["correction"]
            and (row["kind"], row["game_id"], row["game_date"]) == game_key
            and row["revision"] == desired["original_revision"]
            for row in rows
        )
        if not matching_original:
            raise ValueError(
                "correction manifest original revision must reference the "
                "same-game canonical row"
            )
    rows[:] = manifest.append_row(
        kind,
        desired,
        before_append=before_append,
    )
    return datetime.fromisoformat(str(desired["stored_at"]))


def _preflight_canonical_record(
    rows: list[dict[str, object]],
    *,
    kind: str,
    game_id: str,
    game_date: date,
    canonical_path: str,
    requested_revision: str,
    correction: bool,
) -> dict[str, object] | None:
    game_date_text = game_date.isoformat()
    matches = [
        row
        for row in rows
        if not row["correction"]
        and row["kind"] == kind
        and row["game_id"] == game_id
        and row["game_date"] == game_date_text
    ]
    if not matches:
        return None
    if len(matches) != 1 or matches[0]["path"] != canonical_path:
        raise FileExistsError("manifest canonical record is conflicting")

    canonical = matches[0]
    if not correction and canonical["revision"] != requested_revision:
        raise FileExistsError(
            "requested canonical revision conflicts with manifest"
        )
    return canonical


def _parse_manifest(data: bytes, expected_kind: str) -> list[dict[str, object]]:
    if not data:
        return []
    if not data.endswith(b"\n"):
        raise ValueError("manifest must end with a complete JSONL record")

    rows: list[dict[str, object]] = []
    paths: set[str] = set()
    revisions: set[str] = set()
    canonical_revisions: dict[tuple[str, str, str], str] = {}
    for raw_line in data.splitlines(keepends=True):
        try:
            row = json.loads(
                raw_line.decode("utf-8"),
                object_pairs_hook=_without_duplicates,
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
        kind = row["kind"]
        game_id = row["game_id"]
        game_date = row["game_date"]
        correction = row["correction"]
        assert isinstance(kind, str)
        assert isinstance(game_id, str)
        assert isinstance(game_date, str)
        assert isinstance(correction, bool)
        game_key = (kind, game_id, game_date)
        if correction:
            if canonical_revisions.get(game_key) != row["original_revision"]:
                raise ValueError(
                    "correction manifest original revision does not reference "
                    "the same-game canonical row"
                )
        else:
            canonical_revisions[game_key] = revision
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
    if kind in {"postgame", "audits"}:
        try:
            id_date = _game_id_date(game_id)
        except ValueError as error:
            raise ValueError("manifest game_id is not date-bearing") from error
        if id_date != parsed_date:
            raise ValueError("manifest game_date does not match game_id")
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
    expected_path = f"{kind}/{game_date}/{filename}"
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
    if (
        timestamp.utcoffset() != timedelta(hours=9)
        or timestamp.isoformat() != stored_at
    ):
        raise ValueError("manifest stored_at must be canonical KST")


def _is_revision(value: object) -> bool:
    if type(value) is not str or not value.startswith(_SHA_PREFIX):
        return False
    digest = value[len(_SHA_PREFIX) :]
    return len(digest) == 64 and all(
        character in "0123456789abcdef" for character in digest
    )


def _without_duplicates(
    pairs: list[tuple[object, object]],
) -> dict[object, object]:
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


def _identity(file_stat: os.stat_result) -> _FileIdentity:
    return _FileIdentity(
        file_stat.st_dev,
        file_stat.st_ino,
        file_stat.st_mode,
    )


def _stat_signature(
    file_stat: os.stat_result,
) -> tuple[int, int, int, int, int, int, int]:
    return (
        file_stat.st_dev,
        file_stat.st_ino,
        file_stat.st_mode,
        file_stat.st_nlink,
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
