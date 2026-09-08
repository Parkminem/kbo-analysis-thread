"""Content-addressed immutable storage for game artifacts."""

from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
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

# These limits cover decades of KBO games and corrections while bounding every
# allocation made while scanning an untrusted manifest.
_MAX_MANIFEST_BYTES = 64 * 1024 * 1024
_MAX_MANIFEST_ROWS = 100_000
_MAX_MANIFEST_LINE_BYTES = 64 * 1024
_MAX_SOURCE_HASHES = 512
_MANIFEST_READ_CHUNK = 64 * 1024
_MAX_ARTIFACT_BYTES = 16 * 1024 * 1024


class ArtifactStoreError(Exception):
    """Base class for artifact-store failures."""


class ArtifactConflictError(FileExistsError, ArtifactStoreError):
    """An immutable artifact or manifest identity conflicts with a write."""


class ArtifactCorruptionError(ValueError, ArtifactStoreError):
    """Persisted artifact-store state is malformed or internally inconsistent."""


class ArtifactRevisionMismatchError(ArtifactCorruptionError):
    """Manifest-selected artifact bytes do not match their recorded revision."""


class ArtifactSelectionCorruptionError(ArtifactCorruptionError):
    """A manifest-selected artifact location or file is no longer trustworthy."""


class UnsafeArtifactPathError(ValueError, ArtifactStoreError):
    """A requested or persisted path cannot be traversed safely."""


class ManualRecoveryRequiredError(ArtifactConflictError):
    """A final artifact exists with bytes that cannot be repaired automatically."""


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


@dataclass(frozen=True)
class _IndexedRecord:
    kind: str
    game_id: str
    game_date: date
    path: str
    revision: str
    correction: bool
    original_revision: str | None
    source_hashes: tuple[str, ...]
    identity_digest: bytes
    stored_at: datetime


@dataclass(frozen=True)
class _CanonicalRecord:
    kind: str
    game_id: str
    game_date: date
    path: str
    revision: str
    stored_at: datetime


@dataclass
class _ManifestIndex:
    kind: str
    byte_size: int = 0
    row_count: int = 0
    prefix_size: int = 0
    prefix_digest: bytes = field(default_factory=lambda: hashlib.sha256().digest())
    prefix_signature: tuple[int, int, int, int, int, int, int] | None = None
    by_path: dict[str, _IndexedRecord] = field(default_factory=dict)
    by_revision: dict[str, _IndexedRecord] = field(default_factory=dict)
    canonical_by_game: dict[tuple[str, str], _CanonicalRecord] = field(
        default_factory=dict
    )
    latest_by_game: dict[tuple[str, str], _IndexedRecord] = field(
        default_factory=dict
    )

    def canonical(self, kind: str, game_id: str) -> _CanonicalRecord | None:
        return self.canonical_by_game.get((kind, game_id))

    def latest(self, kind: str, game_id: str) -> _IndexedRecord | None:
        return self.latest_by_game.get((kind, game_id))

    def matching_stored_at(self, desired: dict[str, object]) -> datetime | None:
        path = desired["path"]
        revision = desired["revision"]
        assert isinstance(path, str)
        assert isinstance(revision, str)
        by_path = self.by_path.get(path)
        by_revision = self.by_revision.get(revision)
        if by_path is None and by_revision is None:
            return None
        if (
            by_path is None
            or by_revision is None
            or by_path is not by_revision
            or by_path.identity_digest != _manifest_identity_digest(desired)
        ):
            raise ArtifactConflictError("manifest contains a conflicting record")
        return by_path.stored_at

    def require_capacity(self, encoded_rows: tuple[bytes, ...]) -> None:
        if self.row_count + len(encoded_rows) > _MAX_MANIFEST_ROWS:
            raise ArtifactCorruptionError("manifest row limit would be exceeded")
        if any(len(encoded) > _MAX_MANIFEST_LINE_BYTES for encoded in encoded_rows):
            raise ArtifactCorruptionError("manifest row exceeds line byte limit")
        if self.byte_size + sum(map(len, encoded_rows)) > _MAX_MANIFEST_BYTES:
            raise ArtifactCorruptionError("manifest byte limit would be exceeded")

    def check_new(self, row: dict[str, object]) -> _IndexedRecord:
        _validate_manifest_row(row, self.kind)
        path = row["path"]
        revision = row["revision"]
        stored_at = row["stored_at"]
        game_id = row["game_id"]
        game_date = row["game_date"]
        correction = row["correction"]
        original_revision = row["original_revision"]
        source_hashes = row["source_hashes"]
        assert isinstance(path, str)
        assert isinstance(revision, str)
        assert isinstance(stored_at, str)
        assert isinstance(game_id, str)
        assert isinstance(game_date, str)
        assert isinstance(correction, bool)
        assert original_revision is None or isinstance(original_revision, str)
        assert isinstance(source_hashes, list)
        if path in self.by_path or revision in self.by_revision:
            raise ArtifactConflictError(
                "manifest contains duplicate conflicting records"
            )

        game_key = (self.kind, game_id)
        canonical = self.canonical_by_game.get(game_key)
        if correction:
            if (
                canonical is None
                or canonical.revision != row["original_revision"]
                or canonical.game_date.isoformat() != game_date
            ):
                raise ArtifactCorruptionError(
                    "correction manifest original revision does not reference "
                    "the canonical game identity"
                )
        elif canonical is not None:
            raise ArtifactCorruptionError(
                "manifest contains multiple canonical rows for one game identity"
            )
        return _IndexedRecord(
            kind=self.kind,
            game_id=game_id,
            game_date=date.fromisoformat(game_date),
            path=path,
            revision=revision,
            correction=correction,
            original_revision=original_revision,
            source_hashes=tuple(source_hashes),
            identity_digest=_manifest_identity_digest(row),
            stored_at=datetime.fromisoformat(stored_at),
        )

    def add(self, row: dict[str, object], *, encoded_size: int) -> None:
        record = self.check_new(row)
        self.by_path[record.path] = record
        self.by_revision[record.revision] = record
        if not row["correction"]:
            game_id = row["game_id"]
            game_date = row["game_date"]
            assert isinstance(game_id, str)
            assert isinstance(game_date, str)
            self.canonical_by_game[(self.kind, game_id)] = _CanonicalRecord(
                kind=self.kind,
                game_id=game_id,
                game_date=date.fromisoformat(game_date),
                path=record.path,
                revision=record.revision,
                stored_at=record.stored_at,
            )
        self.latest_by_game[(self.kind, record.game_id)] = record
        self.row_count += 1
        self.byte_size += encoded_size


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

    def read_index(self, kind: str) -> _ManifestIndex:
        self.validate()
        before = os.fstat(self.fd)
        if before.st_size > _MAX_MANIFEST_BYTES:
            raise ArtifactCorruptionError("manifest exceeds byte limit")
        index = _read_manifest_index(self.fd, kind, before.st_size)
        after = os.fstat(self.fd)
        self.validate()
        if _stat_signature(before) != _stat_signature(after):
            raise ArtifactConflictError("manifest changed while it was read")
        index.prefix_signature = _stat_signature(after)
        return index

    def append_row(
        self,
        kind: str,
        row: dict[str, object],
        index: _ManifestIndex,
        *,
        before_append: Callable[[], None],
    ) -> None:
        _validate_manifest_row(row, kind)
        encoded = _manifest_bytes(row)
        index.check_new(row)
        index.require_capacity((encoded,))
        self.validate()
        before_append()
        _verify_manifest_prefix(self, index)
        _write_all(self.fd, encoded)
        os.fsync(self.fd)
        _fsync_directory(self.directory.fd)
        final_signature, final_digest = _verify_manifest_append(
            self,
            index,
            encoded,
        )
        index.add(row, encoded_size=len(encoded))
        index.prefix_size = index.byte_size
        index.prefix_digest = final_digest
        index.prefix_signature = final_signature


class ArtifactStore:
    """Publish canonical game artifacts without replacing existing bytes.

    Artifact files live below ``<kind>/YYYY-MM-DD``. One append-only,
    canonical JSONL manifest per kind lives at ``manifests/<kind>.jsonl``.
    Manifest scans are capped at 64 MiB, 100,000 rows, 64 KiB per row, and
    512 source hashes per row. Corrections remain in their canonical game's
    manifest-recorded date directory even when a Pregame schedule is changed.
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
        requested_game_date = _artifact_date(kind, artifact)
        artifact_bytes = _canonical_bytes(artifact)
        if len(artifact_bytes) > _MAX_ARTIFACT_BYTES:
            raise ArtifactCorruptionError("artifact exceeds byte limit")
        revision = _revision(artifact_bytes)
        source_hashes = _source_hashes(artifact)
        stored_at = self._now()
        requested_date_name = requested_game_date.isoformat()

        with ExitStack() as stack:
            root = _open_root(self.root)
            stack.callback(os.close, root.fd)
            retained_artifacts: list[_ArtifactBinding] = []

            with _locked_manifest(root, kind) as manifest:
                index = manifest.read_index(kind)
                manifest_canonical = index.canonical(kind, artifact.game_id)
                canonical_name = f"{artifact.game_id}.json"
                requested_canonical_path = (
                    self.root
                    / kind
                    / requested_date_name
                    / canonical_name
                )

                if correction and manifest_canonical is not None:
                    game_date = manifest_canonical.game_date
                    date_name = game_date.isoformat()
                    canonical_path = self.root / manifest_canonical.path
                    expected_canonical_path = (
                        self.root / kind / date_name / canonical_name
                    )
                    if canonical_path != expected_canonical_path:
                        raise ArtifactCorruptionError(
                            "manifest canonical path does not match game identity"
                        )
                else:
                    game_date = requested_game_date
                    date_name = requested_date_name
                    canonical_path = requested_canonical_path

                canonical_row = _manifest_row(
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
                )
                if not correction:
                    if manifest_canonical is not None and (
                        manifest_canonical.game_date != requested_game_date
                        or manifest_canonical.path
                        != requested_canonical_path.relative_to(self.root).as_posix()
                        or manifest_canonical.revision != revision
                    ):
                        raise ArtifactConflictError(
                            "canonical game identity already exists in manifest"
                        )
                    _preflight_manifest_record(index, canonical_row)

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
                        index,
                        canonical_row,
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
                        and manifest_canonical.revision != original_revision
                    ):
                        raise ArtifactConflictError(
                            "canonical artifact revision conflicts with manifest"
                        )
                    original_hashes = _source_hashes(original)
                    original_row = _manifest_row(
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
                    )
                    _preflight_manifest_record(index, original_row)
                    original_stored_at = _ensure_manifest_record(
                        manifest,
                        index,
                        original_row,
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
                        correction_row = _manifest_row(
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
                        )
                        _preflight_manifest_record(index, correction_row)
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
                            index,
                            correction_row,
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


def read_latest_artifact(
    root: str | os.PathLike[str],
    kind: str,
    game_id: str,
    *,
    game_date: date | None = None,
) -> tuple[GameArtifact, StoredArtifact]:
    """Read the latest manifest-selected immutable artifact for one game."""

    artifact_type = _artifact_type(kind)
    _validate_segment(game_id, "game_id")
    if game_date is not None and type(game_date) is not date:
        raise TypeError("game_date must be a date")
    store_root = Path(os.path.abspath(os.fspath(root)))

    with ExitStack() as stack:
        root_binding = _open_existing_root(store_root)
        stack.callback(os.close, root_binding.fd)
        with _locked_read_manifest(root_binding, kind) as manifest:
            index = manifest.read_index(kind)
            record = index.latest(kind, game_id)
            if record is None:
                raise FileNotFoundError(
                    f"manifest has no {kind} artifact for {game_id}"
                )
            if game_date is not None and record.game_date != game_date:
                raise ArtifactCorruptionError(
                    "manifest game date contradicts requested game date"
                )

            date_name = record.game_date.isoformat()
            expected_prefix = f"{kind}/{date_name}/"
            if not record.path.startswith(expected_prefix):
                raise ArtifactCorruptionError(
                    "manifest-selected artifact path is inconsistent"
                )
            try:
                kind_directory = _open_existing_child_directory(root_binding, kind)
                stack.callback(os.close, kind_directory.fd)
                date_directory = _open_existing_child_directory(
                    kind_directory, date_name
                )
                stack.callback(os.close, date_directory.fd)
                chain = _DirectoryChain(
                    root=root_binding,
                    kind=kind_directory,
                    kind_name=kind,
                    date=date_directory,
                    date_name=date_name,
                )
                artifact_binding = _open_existing_artifact(
                    chain, record.path.removeprefix(expected_prefix)
                )
            except (
                FileNotFoundError,
                UnsafeArtifactPathError,
                ArtifactConflictError,
                ArtifactCorruptionError,
                OSError,
            ) as error:
                raise ArtifactSelectionCorruptionError(
                    "manifest-selected artifact cannot be opened safely"
                ) from error
            stack.callback(artifact_binding.close)
            manifest.validate()
            try:
                artifact_binding.validate(chain)
            except (
                ArtifactConflictError,
                UnsafeArtifactPathError,
                OSError,
            ) as error:
                raise ArtifactSelectionCorruptionError(
                    "manifest-selected artifact changed while opening"
                ) from error

            if _revision(artifact_binding.data) != record.revision:
                raise ArtifactRevisionMismatchError(
                    "manifest-selected artifact revision does not match bytes"
                )
            try:
                artifact = _validate_canonical_artifact(
                    artifact_binding.data,
                    artifact_type,
                    game_id,
                    record.game_date,
                    kind,
                )
            except ManualRecoveryRequiredError as error:
                raise ArtifactSelectionCorruptionError(
                    "manifest-selected artifact is invalid"
                ) from error
            if _source_hashes(artifact) != record.source_hashes:
                raise ArtifactSelectionCorruptionError(
                    "manifest source hashes contradict selected artifact"
                )
            manifest.validate()
            try:
                artifact_binding.validate(chain)
            except (
                ArtifactConflictError,
                UnsafeArtifactPathError,
                OSError,
            ) as error:
                raise ArtifactSelectionCorruptionError(
                    "manifest-selected artifact changed while reading"
                ) from error

            return artifact, StoredArtifact(
                kind=record.kind,
                game_id=record.game_id,
                game_date=record.game_date,
                path=store_root.joinpath(*record.path.split("/")),
                revision=record.revision,
                correction=record.correction,
                original_revision=record.original_revision,
                source_hashes=record.source_hashes,
                stored_at=record.stored_at,
            )


def _artifact_type(kind: str) -> ArtifactType:
    _validate_segment(kind, "kind")
    if kind not in _KIND_TYPES:
        raise ValueError(f"unsupported artifact kind: {kind!r}")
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
        raise UnsafeArtifactPathError(f"unsafe {name} path segment")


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
        raise UnsafeArtifactPathError(
            "artifact store root is unavailable"
        ) from error
    if not stat.S_ISDIR(path_stat.st_mode) or stat.S_ISLNK(path_stat.st_mode):
        raise UnsafeArtifactPathError(
            "artifact store root must be a real directory"
        )

    try:
        fd = os.open(root, _directory_flags())
    except OSError as error:
        raise UnsafeArtifactPathError(
            "artifact store root cannot be opened safely"
        ) from error
    try:
        opened = os.fstat(fd)
        if (
            not stat.S_ISDIR(opened.st_mode)
            or _identity(opened) != _identity(path_stat)
        ):
            raise ArtifactConflictError("artifact store root changed while opening")
        return _DirectoryBinding(fd=fd, path=root, identity=_identity(opened))
    except BaseException:
        os.close(fd)
        raise


def _open_existing_root(root: Path) -> _DirectoryBinding:
    try:
        path_stat = root.lstat()
    except OSError as error:
        raise UnsafeArtifactPathError(
            "artifact store root is unavailable"
        ) from error
    if not stat.S_ISDIR(path_stat.st_mode) or stat.S_ISLNK(path_stat.st_mode):
        raise UnsafeArtifactPathError(
            "artifact store root must be a real directory"
        )
    try:
        fd = os.open(root, _directory_flags())
    except OSError as error:
        raise UnsafeArtifactPathError(
            "artifact store root cannot be opened safely"
        ) from error
    try:
        opened = os.fstat(fd)
        if (
            not stat.S_ISDIR(opened.st_mode)
            or _identity(opened) != _identity(path_stat)
        ):
            raise ArtifactConflictError(
                "artifact store root changed while opening"
            )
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
        raise UnsafeArtifactPathError(
            f"store directory {name!r} cannot be opened safely"
        ) from error
    try:
        opened = os.fstat(fd)
        path_stat = os.stat(name, dir_fd=parent.fd, follow_symlinks=False)
        if (
            not stat.S_ISDIR(opened.st_mode)
            or stat.S_ISLNK(path_stat.st_mode)
            or _identity(opened) != _identity(path_stat)
        ):
            raise UnsafeArtifactPathError(f"store directory {name!r} is unsafe")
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


def _open_existing_child_directory(
    parent: _DirectoryBinding,
    name: str,
) -> _DirectoryBinding:
    _validate_segment(name, "directory")
    try:
        fd = os.open(name, _directory_flags(), dir_fd=parent.fd)
    except OSError as error:
        raise UnsafeArtifactPathError(
            f"store directory {name!r} cannot be opened safely"
        ) from error
    try:
        opened = os.fstat(fd)
        path_stat = os.stat(name, dir_fd=parent.fd, follow_symlinks=False)
        if (
            not stat.S_ISDIR(opened.st_mode)
            or stat.S_ISLNK(path_stat.st_mode)
            or _identity(opened) != _identity(path_stat)
        ):
            raise UnsafeArtifactPathError(f"store directory {name!r} is unsafe")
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
        raise ArtifactConflictError(
            "artifact store root pathname changed"
        ) from error
    if (
        not stat.S_ISDIR(descriptor_stat.st_mode)
        or not stat.S_ISDIR(path_stat.st_mode)
        or stat.S_ISLNK(path_stat.st_mode)
        or _identity(descriptor_stat) != binding.identity
        or _identity(path_stat) != binding.identity
    ):
        raise ArtifactConflictError("artifact store root pathname changed")


def _validate_child_directory(
    parent: _DirectoryBinding,
    name: str,
    child: _DirectoryBinding,
) -> None:
    try:
        descriptor_stat = os.fstat(child.fd)
        path_stat = os.stat(name, dir_fd=parent.fd, follow_symlinks=False)
    except OSError as error:
        raise ArtifactConflictError(
            f"store directory {name!r} pathname changed"
        ) from error
    if (
        not stat.S_ISDIR(descriptor_stat.st_mode)
        or not stat.S_ISDIR(path_stat.st_mode)
        or stat.S_ISLNK(path_stat.st_mode)
        or _identity(descriptor_stat) != child.identity
        or _identity(path_stat) != child.identity
    ):
        raise ArtifactConflictError(f"store directory {name!r} pathname changed")


def _validate_directory_chain(chain: _DirectoryChain) -> None:
    _validate_root_directory(chain.root)
    _validate_child_directory(chain.root, chain.kind_name, chain.kind)
    _validate_child_directory(chain.kind, chain.date_name, chain.date)


@contextmanager
def _locked_manifest(
    root: _DirectoryBinding,
    kind: str,
) -> Iterator[_ManifestBinding]:
    with ExitStack() as stack:
        manifests = _open_child_directory(root, "manifests")
        stack.callback(os.close, manifests.fd)
        name = f"{kind}.jsonl"
        manifest_fd = _open_manifest(manifests.fd, name)
        stack.callback(os.close, manifest_fd)
        fcntl.flock(manifest_fd, fcntl.LOCK_EX)
        file_stat = os.fstat(manifest_fd)
        binding = _ManifestBinding(
            root=root,
            directory=manifests,
            fd=manifest_fd,
            name=name,
            identity=_identity(file_stat),
        )
        binding.validate()
        operation_error: BaseException | None = None
        operation_traceback = None
        try:
            yield binding
        except BaseException as error:
            operation_error = error
            operation_traceback = error.__traceback__

        cleanup_errors: list[tuple[str, BaseException]] = []
        for stage, operation in (
            ("manifest validation before unlock", binding.validate),
            (
                "manifest unlock",
                lambda: fcntl.flock(manifest_fd, fcntl.LOCK_UN),
            ),
            ("manifest validation after unlock", binding.validate),
        ):
            try:
                operation()
            except BaseException as error:
                cleanup_errors.append((stage, error))

        if operation_error is not None:
            for stage, cleanup_error in cleanup_errors:
                operation_error.add_note(
                    f"{stage} failed: {type(cleanup_error).__name__}: "
                    f"{cleanup_error}"
                )
            raise operation_error.with_traceback(operation_traceback)
        if cleanup_errors:
            stage, cleanup_error = cleanup_errors[0]
            for extra_stage, extra_error in cleanup_errors[1:]:
                cleanup_error.add_note(
                    f"{extra_stage} also failed: {type(extra_error).__name__}: "
                    f"{extra_error}"
                )
            cleanup_error.add_note(f"cleanup stage: {stage}")
            raise cleanup_error


@contextmanager
def _locked_read_manifest(
    root: _DirectoryBinding,
    kind: str,
) -> Iterator[_ManifestBinding]:
    with ExitStack() as stack:
        manifests = _open_existing_child_directory(root, "manifests")
        stack.callback(os.close, manifests.fd)
        name = f"{kind}.jsonl"
        manifest_fd = _open_readonly_nofollow(manifests.fd, name)
        stack.callback(os.close, manifest_fd)
        fcntl.flock(manifest_fd, fcntl.LOCK_SH)
        binding = _ManifestBinding(
            root=root,
            directory=manifests,
            fd=manifest_fd,
            name=name,
            identity=_identity(os.fstat(manifest_fd)),
        )
        try:
            binding.validate()
            yield binding
            binding.validate()
        finally:
            fcntl.flock(manifest_fd, fcntl.LOCK_UN)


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
            raise UnsafeArtifactPathError(
                "manifest cannot be opened safely"
            ) from error
    raise ArtifactConflictError("manifest path changed while opening")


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
        raise ArtifactConflictError("manifest pathname changed") from error
    if (
        not stat.S_ISREG(descriptor_stat.st_mode)
        or not stat.S_ISREG(path_stat.st_mode)
        or descriptor_stat.st_nlink != 1
        or path_stat.st_nlink != 1
        or _identity(descriptor_stat) != identity
        or _identity(path_stat) != identity
    ):
        raise ArtifactConflictError(
            "manifest pathname no longer names the locked file"
        )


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
        raise UnsafeArtifactPathError(
            "artifact final cannot be created safely"
        ) from error

    reader_fd: int | None = None
    try:
        initial = os.fstat(writer_fd)
        if not stat.S_ISREG(initial.st_mode) or initial.st_nlink != 1:
            raise ArtifactConflictError(
                "new artifact final is not a private regular file"
            )
        _write_all(writer_fd, data)
        os.fsync(writer_fd)
        written = os.fstat(writer_fd)
        if (
            not stat.S_ISREG(written.st_mode)
            or written.st_nlink != 1
            or written.st_size != len(data)
        ):
            raise ArtifactConflictError("new artifact final changed while writing")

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
            raise ArtifactConflictError(
                "artifact target must be a single-link regular file"
            )
        data = _read_stable_fd(reader_fd)
        if expected is not None and data != expected:
            raise ManualRecoveryRequiredError(
                "existing immutable artifact has different bytes; manual recovery "
                "is required"
            )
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
        raise ArtifactConflictError("artifact final pathname changed") from error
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
        raise ArtifactConflictError(
            "artifact final is not bound to retained descriptors"
        )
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
        raise ArtifactConflictError(
            "artifact final directory descriptor changed"
        )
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
        raise ArtifactConflictError("artifact final pathname changed") from error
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
        raise ArtifactConflictError("artifact final changed during transaction")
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
        raise UnsafeArtifactPathError(
            "artifact target cannot be opened safely"
        ) from error


def _read_stable_fd(fd: int) -> bytes:
    before = os.fstat(fd)
    if before.st_size > _MAX_ARTIFACT_BYTES:
        raise ArtifactCorruptionError("artifact exceeds byte limit")
    data = _read_all_at(fd, max_bytes=_MAX_ARTIFACT_BYTES)
    after = os.fstat(fd)
    if (
        len(data) != before.st_size
        or _stat_signature(before) != _stat_signature(after)
    ):
        raise ArtifactConflictError("file changed while its bytes were read")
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
        raise ManualRecoveryRequiredError(
            "existing canonical artifact is invalid"
        ) from error
    if (
        type(artifact) is not artifact_type
        or artifact.game_id != game_id
        or _canonical_bytes(artifact) != data
    ):
        raise ManualRecoveryRequiredError(
            "existing artifact bytes are not exact canonical JSON"
        )
    try:
        actual_date = _artifact_date(kind, artifact)
    except ValueError as error:
        raise ManualRecoveryRequiredError(
            "existing artifact has an invalid storage date"
        ) from error
    if actual_date != game_date:
        raise ManualRecoveryRequiredError(
            "existing artifact belongs under a different date"
        )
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
    index: _ManifestIndex,
    desired: dict[str, object],
    *,
    before_append: Callable[[], None],
) -> datetime:
    kind = desired["kind"]
    assert isinstance(kind, str)
    _validate_manifest_row(desired, kind)
    existing_stored_at = index.matching_stored_at(desired)
    if existing_stored_at is not None:
        return existing_stored_at
    manifest.append_row(
        kind,
        desired,
        index,
        before_append=before_append,
    )
    return datetime.fromisoformat(str(desired["stored_at"]))


def _preflight_manifest_record(
    index: _ManifestIndex,
    desired: dict[str, object],
) -> datetime | None:
    kind = desired["kind"]
    assert isinstance(kind, str)
    _validate_manifest_row(desired, kind)
    existing_stored_at = index.matching_stored_at(desired)
    if existing_stored_at is None:
        index.check_new(desired)
        index.require_capacity((_manifest_bytes(desired),))
    return existing_stored_at


def _read_manifest_index(
    fd: int,
    expected_kind: str,
    manifest_size: int,
) -> _ManifestIndex:
    if manifest_size > _MAX_MANIFEST_BYTES:
        raise ArtifactCorruptionError("manifest exceeds byte limit")
    index = _ManifestIndex(expected_kind)
    prefix_hasher = hashlib.sha256()
    for raw_line in _iter_manifest_lines(fd, manifest_size):
        prefix_hasher.update(raw_line)
        if index.row_count >= _MAX_MANIFEST_ROWS:
            raise ArtifactCorruptionError("manifest exceeds row limit")
        try:
            row = json.loads(
                raw_line.decode("utf-8"),
                object_pairs_hook=_without_duplicates,
            )
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
            raise ArtifactCorruptionError(
                "manifest contains malformed JSON"
            ) from error
        try:
            _validate_manifest_row(row, expected_kind)
        except ValueError as error:
            raise ArtifactCorruptionError(
                "manifest record failed structural validation"
            ) from error
        if _manifest_bytes(row) != raw_line:
            raise ArtifactCorruptionError(
                "manifest record is not canonical JSON"
            )
        index.add(row, encoded_size=len(raw_line))
    if index.byte_size != manifest_size:
        raise ArtifactCorruptionError("manifest scan did not consume exact bytes")
    index.prefix_size = manifest_size
    index.prefix_digest = prefix_hasher.digest()
    index.prefix_signature = _stat_signature(os.fstat(fd))
    return index


def _manifest_prefix_hasher(fd: int, prefix_size: int):
    hasher = hashlib.sha256()
    offset = 0
    while offset < prefix_size:
        read_size = min(_MANIFEST_READ_CHUNK, prefix_size - offset)
        chunk = _pread_bytes(fd, read_size, offset)
        if len(chunk) != read_size:
            raise ArtifactCorruptionError(
                "manifest prefix ended during digest verification"
            )
        hasher.update(chunk)
        offset += read_size
    return hasher


def _manifest_path_stat(binding: _ManifestBinding) -> os.stat_result:
    try:
        return os.stat(
            binding.name,
            dir_fd=binding.directory.fd,
            follow_symlinks=False,
        )
    except OSError as error:
        raise ArtifactConflictError("manifest pathname changed") from error


def _verify_manifest_prefix(
    binding: _ManifestBinding,
    index: _ManifestIndex,
) -> None:
    expected_signature = index.prefix_signature
    if expected_signature is None:
        raise ArtifactCorruptionError("manifest index is missing its file signature")

    before = os.fstat(binding.fd)
    if (
        index.prefix_size != index.byte_size
        or before.st_size != index.prefix_size
        or _stat_signature(before) != expected_signature
    ):
        raise ArtifactCorruptionError("manifest changed before append")
    digest = _manifest_prefix_hasher(binding.fd, index.prefix_size).digest()
    after = os.fstat(binding.fd)
    binding.validate()
    path_stat = _manifest_path_stat(binding)
    if (
        _stat_signature(after) != expected_signature
        or _stat_signature(path_stat) != expected_signature
        or digest != index.prefix_digest
    ):
        raise ArtifactCorruptionError("manifest prefix changed before append")


def _verify_manifest_append(
    binding: _ManifestBinding,
    index: _ManifestIndex,
    encoded: bytes,
) -> tuple[tuple[int, int, int, int, int, int, int], bytes]:
    if index.prefix_size != index.byte_size:
        raise ArtifactCorruptionError("manifest index prefix size is inconsistent")
    expected_size = index.prefix_size + len(encoded)
    after_fsync = os.fstat(binding.fd)
    if (
        _identity(after_fsync) != binding.identity
        or after_fsync.st_size != expected_size
    ):
        raise ArtifactCorruptionError(
            "manifest append did not retain descriptor identity and size"
        )

    appended = _pread_bytes(binding.fd, len(encoded), index.prefix_size)
    if appended != encoded:
        raise ArtifactCorruptionError("manifest appended bytes differ from row")
    prefix_hasher = _manifest_prefix_hasher(binding.fd, index.prefix_size)
    if prefix_hasher.digest() != index.prefix_digest:
        raise ArtifactCorruptionError("manifest prefix changed during append")

    binding.validate()
    final_fd_stat = os.fstat(binding.fd)
    final_path_stat = _manifest_path_stat(binding)
    final_signature = _stat_signature(final_fd_stat)
    if (
        final_signature != _stat_signature(after_fsync)
        or _stat_signature(final_path_stat) != final_signature
        or final_fd_stat.st_size != expected_size
    ):
        raise ArtifactCorruptionError(
            "manifest changed during post-append verification"
        )

    # This exact prefix-and-range verification is the append linearization point.
    prefix_hasher.update(encoded)
    return final_signature, prefix_hasher.digest()


def _iter_manifest_lines(fd: int, manifest_size: int) -> Iterator[bytes]:
    offset = 0
    buffer = bytearray()
    while offset < manifest_size:
        read_size = min(
            _MANIFEST_READ_CHUNK,
            _MAX_MANIFEST_LINE_BYTES + 1,
            manifest_size - offset,
        )
        chunk = _pread_bytes(fd, read_size, offset)
        if len(chunk) != read_size:
            raise ArtifactCorruptionError("manifest ended during streaming read")
        offset += len(chunk)
        buffer.extend(chunk)

        while True:
            newline = buffer.find(b"\n")
            if newline < 0:
                if len(buffer) > _MAX_MANIFEST_LINE_BYTES:
                    raise ArtifactCorruptionError(
                        "manifest line exceeds byte limit"
                    )
                break
            line_size = newline + 1
            if line_size > _MAX_MANIFEST_LINE_BYTES:
                raise ArtifactCorruptionError("manifest line exceeds byte limit")
            yield bytes(buffer[:line_size])
            del buffer[:line_size]

    if buffer:
        raise ArtifactCorruptionError(
            "manifest must end with a complete JSONL record"
        )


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
        or len(source_hashes) > _MAX_SOURCE_HASHES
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


def _manifest_identity_digest(row: dict[str, object]) -> bytes:
    return hashlib.sha256(_manifest_bytes(_without_stored_at(row))).digest()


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


def _read_all_at(fd: int, *, max_bytes: int = _MAX_ARTIFACT_BYTES) -> bytes:
    os.lseek(fd, 0, os.SEEK_SET)
    chunks = []
    total = 0
    while True:
        chunk = os.read(fd, min(65_536, max_bytes + 1 - total))
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)
        total += len(chunk)
        if total > max_bytes:
            raise ArtifactCorruptionError("artifact exceeds byte limit")


def _pread_bytes(fd: int, size: int, offset: int) -> bytes:
    chunks: list[bytes] = []
    remaining = size
    current_offset = offset
    if hasattr(os, "pread"):
        while remaining:
            chunk = os.pread(fd, remaining, current_offset)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
            current_offset += len(chunk)
        return b"".join(chunks)

    original_offset = os.lseek(fd, 0, os.SEEK_CUR)
    try:
        os.lseek(fd, offset, os.SEEK_SET)
        while remaining:
            chunk = os.read(fd, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)
    finally:
        os.lseek(fd, original_offset, os.SEEK_SET)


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


__all__ = [
    "ArtifactConflictError",
    "ArtifactCorruptionError",
    "ArtifactRevisionMismatchError",
    "ArtifactSelectionCorruptionError",
    "ArtifactStore",
    "ArtifactStoreError",
    "ManualRecoveryRequiredError",
    "StoredArtifact",
    "UnsafeArtifactPathError",
    "read_latest_artifact",
]
