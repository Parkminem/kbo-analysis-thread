from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, replace
from datetime import datetime
import fcntl
import json
import math
import os
from pathlib import Path
import secrets
import stat
import time

from analysis_tools.pregame_pipeline.prepared_cache import (
    canonical_json_bytes,
)

from .contracts import OperationState, StageCheckpoint


_SCHEMA_VERSION = "pregame-operation.v1"
_MAX_STATE_BYTES = 16 * 1024 * 1024
_MILESTONE_FIELDS = {
    "lineup": "lineup_captured_at",
    "prepare": "prepare_ready_at",
    "analysis": "analysis_ready_at",
    "v1": "v1_received_at",
    "publish": "published_at",
}
_STATE_TIMESTAMP_FIELDS = (
    "request_received_at",
    "final_request_received_at",
    "lineup_captured_at",
    "prepare_ready_at",
    "analysis_ready_at",
    "v1_received_at",
    "published_at",
)


def _aware_datetime(value: datetime | str, *, label: str) -> datetime:
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError as error:
            raise ValueError(f"{label} must be a valid ISO timestamp") from error
    elif isinstance(value, datetime):
        parsed = value
    else:
        raise TypeError(f"{label} must be a datetime or ISO timestamp")
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{label} must be timezone-aware")
    return parsed


def _nonnegative_seconds(value: float, *, label: str) -> float:
    seconds = float(value)
    if not math.isfinite(seconds):
        raise ValueError(f"{label} must be finite")
    if seconds < 0:
        raise ValueError(f"{label} must be non-negative")
    return seconds


def _validate_checkpoint_timing(checkpoint: StageCheckpoint) -> None:
    elapsed = _nonnegative_seconds(
        checkpoint.elapsed_seconds,
        label=f"{checkpoint.stage}.elapsed_seconds",
    )
    external = _nonnegative_seconds(
        checkpoint.external_wait_seconds,
        label=f"{checkpoint.stage}.external_wait_seconds",
    )
    operator = _nonnegative_seconds(
        checkpoint.operator_wait_seconds,
        label=f"{checkpoint.stage}.operator_wait_seconds",
    )
    if external + operator > elapsed:
        raise ValueError(
            f"{checkpoint.stage} external_wait_seconds + "
            "operator_wait_seconds must not exceed elapsed_seconds"
        )


def _validate_state(state: OperationState) -> None:
    if type(state.generation) is not int or state.generation < 0:
        raise ValueError("operation state generation must be a non-negative integer")
    for field in _STATE_TIMESTAMP_FIELDS:
        value = getattr(state, field)
        if value is not None:
            _aware_datetime(value, label=field)
    for checkpoint in state.checkpoints:
        _aware_datetime(checkpoint.started_at, label=f"{checkpoint.stage}.started_at")
        if checkpoint.ended_at is not None:
            _aware_datetime(checkpoint.ended_at, label=f"{checkpoint.stage}.ended_at")
        _validate_checkpoint_timing(checkpoint)


def _with_checkpoint(
    state: OperationState,
    checkpoint: StageCheckpoint,
) -> OperationState:
    rows = list(state.checkpoints)
    for index in range(len(rows) - 1, -1, -1):
        current = rows[index]
        if current.stage != checkpoint.stage:
            continue
        if current.status == "running":
            rows[index] = checkpoint
            return replace(state, checkpoints=tuple(rows))
        break
    rows.append(checkpoint)
    return replace(state, checkpoints=tuple(rows))


def _latest_checkpoint(
    state: OperationState, stage: str
) -> StageCheckpoint | None:
    return next(
        (
            checkpoint
            for checkpoint in reversed(state.checkpoints)
            if checkpoint.stage == stage
        ),
        None,
    )


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _before_state_replace(
    directory_fd,
    temporary_name,
    expected_parent_identity,
    expected_temporary_identity,
):
    """Test seam immediately before state publication."""


def _before_artifact_replace(
    directory_fd,
    temporary_name,
    expected_parent_identity,
    expected_temporary_identity,
):
    """Test seam immediately before operation artifact publication."""


class OperationStore:
    def __init__(
        self,
        repository_root,
        game_date,
        *,
        clock,
        monotonic_clock=time.perf_counter,
    ):
        self.repository_root = Path(repository_root).absolute()
        self._operation_parts = (
            "cache",
            "pregame",
            game_date.isoformat(),
            "operations",
        )
        self.path = (
            self.repository_root
            / "cache"
            / "pregame"
            / game_date.isoformat()
            / "operations"
            / "state.json"
        )
        self.clock = clock
        self.monotonic_clock = monotonic_clock
        self._active: dict[str, tuple[str, str, float]] = {}

    def _now(self) -> datetime:
        return _aware_datetime(self.clock(), label="clock timestamp")

    def start(self, *, request_received_at) -> OperationState:
        received = _aware_datetime(
            request_received_at, label="request_received_at"
        ).isoformat()
        with self._locked_directory(create=True) as (
            directory_fd,
            parent_identity,
        ):
            existing = self._read_state(directory_fd, missing_ok=True)
            if existing is not None:
                return existing
            state = OperationState(
                schema_version=_SCHEMA_VERSION,
                game_date=self.path.parents[1].name,
                request_received_at=received,
                lineup_captured_at=None,
                prepare_ready_at=None,
                analysis_ready_at=None,
                v1_received_at=None,
                published_at=None,
                resume_count=0,
                source_retry_count=0,
                checkpoints=(),
            )
            return self._commit_state(
                directory_fd,
                parent_identity,
                state,
                current_generation=0,
            )

    def ensure_final_request(self, *, request_received_at) -> OperationState:
        received = _aware_datetime(
            request_received_at, label="final_request_received_at"
        ).isoformat()

        def update(state):
            if state.final_request_received_at is not None:
                return state
            return replace(state, final_request_received_at=received)

        return self._mutate(update)

    def begin(self, stage, *, input_hash) -> OperationState:
        started = self._now().isoformat()
        monotonic_started = self.monotonic_clock()
        active = self._active.get(stage)
        created = False

        def update(state):
            nonlocal created
            running = _latest_checkpoint(state, stage)
            if (
                running is not None
                and running.status == "running"
                and running.input_hash == input_hash
            ):
                return state
            reusable = next(
                (
                    row
                    for row in reversed(state.checkpoints)
                    if row.stage == stage
                    and row.status == "complete"
                    and row.input_hash == input_hash
                    and row.output_hash
                ),
                None,
            )
            if reusable is not None:
                return state
            checkpoint = StageCheckpoint(
                stage=stage,
                status="running",
                started_at=started,
                ended_at=None,
                input_hash=input_hash,
                output_hash=None,
                elapsed_seconds=0.0,
            )
            created = True
            return _with_checkpoint(state, checkpoint)

        updated = self._mutate(update)
        latest = _latest_checkpoint(updated, stage)
        if latest is not None and latest.status == "running":
            if created:
                self._active[stage] = (
                    input_hash,
                    latest.started_at,
                    monotonic_started,
                )
            elif (
                active is not None
                and (
                    active[0] != input_hash
                    or active[1] != latest.started_at
                )
            ):
                self._active.pop(stage, None)
        return updated

    def complete(
        self,
        stage,
        *,
        input_hash,
        output_hash,
        external_wait_seconds=0.0,
        operator_wait_seconds=0.0,
    ) -> OperationState:
        ended = self._now()
        external = _nonnegative_seconds(
            external_wait_seconds, label="external_wait_seconds"
        )
        operator = _nonnegative_seconds(
            operator_wait_seconds, label="operator_wait_seconds"
        )

        def update(state):
            existing = _latest_checkpoint(state, stage)
            if (
                existing is not None
                and existing.status == "complete"
                and existing.input_hash == input_hash
                and existing.output_hash == output_hash
            ):
                return state
            started_at, elapsed = self._stage_timing(
                stage,
                input_hash=input_hash,
                ended=ended,
                existing=existing,
            )
            checkpoint = StageCheckpoint(
                stage=stage,
                status="complete",
                started_at=started_at,
                ended_at=ended.isoformat(),
                input_hash=input_hash,
                output_hash=output_hash,
                elapsed_seconds=elapsed,
                external_wait_seconds=external,
                operator_wait_seconds=operator,
            )
            _validate_checkpoint_timing(checkpoint)
            updated = _with_checkpoint(state, checkpoint)
            milestone = _MILESTONE_FIELDS.get(stage)
            if milestone is not None:
                updated = replace(
                    updated, **{milestone: ended.isoformat()}
                )
            return updated

        updated = self._mutate(update)
        self._active.pop(stage, None)
        return updated

    def fail(
        self,
        stage,
        *,
        input_hash,
        external_wait_seconds=0.0,
        operator_wait_seconds=0.0,
        source_retry=False,
    ) -> OperationState:
        ended = self._now()
        external = _nonnegative_seconds(
            external_wait_seconds, label="external_wait_seconds"
        )
        operator = _nonnegative_seconds(
            operator_wait_seconds, label="operator_wait_seconds"
        )

        def update(state):
            existing = _latest_checkpoint(state, stage)
            if existing is not None and existing.status == "complete":
                checkpoint_state = state
            else:
                started_at, elapsed = self._stage_timing(
                    stage,
                    input_hash=input_hash,
                    ended=ended,
                    existing=existing,
                )
                checkpoint = StageCheckpoint(
                    stage=stage,
                    status="failed",
                    started_at=started_at,
                    ended_at=ended.isoformat(),
                    input_hash=input_hash,
                    output_hash=None,
                    elapsed_seconds=elapsed,
                    external_wait_seconds=external,
                    operator_wait_seconds=operator,
                )
                _validate_checkpoint_timing(checkpoint)
                checkpoint_state = _with_checkpoint(state, checkpoint)
            return replace(
                checkpoint_state,
                source_retry_count=(
                    checkpoint_state.source_retry_count
                    + int(bool(source_retry))
                ),
            )

        updated = self._mutate(update)
        self._active.pop(stage, None)
        return updated

    def resume(self) -> OperationState:
        self._now()
        self._active.clear()
        return self._mutate(
            lambda state: replace(
                state, resume_count=state.resume_count + 1
            )
        )

    def complete_operator_wait(
        self,
        stage,
        *,
        input_hash,
        output_hash,
    ) -> OperationState:
        ended = self._now()

        def update(state):
            existing = _latest_checkpoint(state, stage)
            if (
                existing is None
                or existing.status != "running"
                or existing.input_hash != input_hash
            ):
                return state
            started = _aware_datetime(
                existing.started_at, label=f"{stage}.started_at"
            )
            elapsed = max(0.0, (ended - started).total_seconds())
            checkpoint = StageCheckpoint(
                stage=stage,
                status="complete",
                started_at=existing.started_at,
                ended_at=ended.isoformat(),
                input_hash=input_hash,
                output_hash=output_hash,
                elapsed_seconds=elapsed,
                operator_wait_seconds=elapsed,
            )
            return _with_checkpoint(state, checkpoint)

        updated = self._mutate(update)
        self._active.pop(stage, None)
        return updated

    def _stage_timing(self, stage, *, input_hash, ended, existing):
        active = self._active.get(stage)
        if active is not None and active[0] == input_hash:
            elapsed = float(self.monotonic_clock() - active[2])
            return active[1], elapsed
        if (
            existing is not None
            and existing.status == "running"
            and existing.input_hash == input_hash
        ):
            started = _aware_datetime(
                existing.started_at, label=f"{stage}.started_at"
            )
            return existing.started_at, (ended - started).total_seconds()
        return ended.isoformat(), 0.0

    def can_reuse(self, stage, input_hash):
        row = next(
            (
                item
                for item in reversed(self.load().checkpoints)
                if item.stage == stage
                and item.status == "complete"
                and item.input_hash == input_hash
                and item.output_hash
            ),
            None,
        )
        return row is not None

    def load(self) -> OperationState:
        with self._locked_directory(create=False, shared=True) as (
            directory_fd,
            _parent_identity,
        ):
            return self._read_state(directory_fd)

    def write(self, state):
        _validate_state(state)
        with self._locked_directory(create=True) as (
            directory_fd,
            parent_identity,
        ):
            current = self._read_state(directory_fd, missing_ok=True)
            current_generation = current.generation if current is not None else 0
            if state.generation != current_generation:
                raise ValueError(
                    "stale operation state generation: "
                    f"expected {current_generation}, got {state.generation}"
                )
            return self._commit_state(
                directory_fd,
                parent_identity,
                state,
                current_generation=current_generation,
            )

    def write_artifact(self, name, data):
        if (
            not isinstance(name, str)
            or not name
            or Path(name).name != name
            or name in {".", "..", self.path.name}
        ):
            raise ValueError("operation artifact name must be a simple filename")
        if not isinstance(data, bytes):
            raise TypeError("operation artifact data must be bytes")
        with self._locked_directory(create=True) as (
            directory_fd,
            parent_identity,
        ):
            self._replace_bytes(
                directory_fd,
                parent_identity,
                target_name=name,
                data=data,
                before_replace=_before_artifact_replace,
            )

    def _mutate(self, transform):
        with self._locked_directory(create=False) as (
            directory_fd,
            parent_identity,
        ):
            state = self._read_state(directory_fd)
            updated = transform(state)
            if not isinstance(updated, OperationState):
                raise TypeError("operation state mutation must return OperationState")
            _validate_state(updated)
            if updated.generation != state.generation:
                raise ValueError(
                    "operation state mutation cannot set generation"
                )
            if updated == state:
                return state
            return self._commit_state(
                directory_fd,
                parent_identity,
                updated,
                current_generation=state.generation,
            )

    @contextmanager
    def _locked_directory(self, *, create, shared=False):
        directory_fd = self._open_operation_directory(create=create)
        locked = False
        try:
            parent_stat = os.fstat(directory_fd)
            parent_identity = (parent_stat.st_dev, parent_stat.st_ino)
            self._verify_operation_parent(directory_fd, parent_identity)
            fcntl.flock(
                directory_fd,
                fcntl.LOCK_SH if shared else fcntl.LOCK_EX,
            )
            locked = True
            self._verify_operation_parent(directory_fd, parent_identity)
            yield directory_fd, parent_identity
        except OSError as error:
            if error.errno in {
                getattr(os, "ELOOP", 62),
                getattr(os, "ENOTDIR", 20),
            }:
                raise ValueError(
                    "operation state parent contains a symlink"
                ) from error
            raise
        finally:
            if locked:
                fcntl.flock(directory_fd, fcntl.LOCK_UN)
            os.close(directory_fd)

    def _open_operation_directory(self, *, create):
        try:
            directory_fd = os.open(
                self.repository_root,
                os.O_RDONLY
                | getattr(os, "O_DIRECTORY", 0)
                | getattr(os, "O_NOFOLLOW", 0),
            )
            for part in self._operation_parts:
                try:
                    entry = os.stat(
                        part,
                        dir_fd=directory_fd,
                        follow_symlinks=False,
                    )
                except FileNotFoundError:
                    if not create:
                        raise
                    try:
                        os.mkdir(part, 0o755, dir_fd=directory_fd)
                    except FileExistsError:
                        pass
                    entry = os.stat(
                        part,
                        dir_fd=directory_fd,
                        follow_symlinks=False,
                    )
                if stat.S_ISLNK(entry.st_mode):
                    raise ValueError(
                        "operation state parent contains a symlink"
                    )
                if not stat.S_ISDIR(entry.st_mode):
                    raise ValueError(
                        "operation state parent must be a directory"
                    )
                next_fd = os.open(
                    part,
                    os.O_RDONLY
                    | getattr(os, "O_DIRECTORY", 0)
                    | getattr(os, "O_NOFOLLOW", 0),
                    dir_fd=directory_fd,
                )
                os.close(directory_fd)
                directory_fd = next_fd
            return directory_fd
        except BaseException:
            if "directory_fd" in locals() and directory_fd >= 0:
                os.close(directory_fd)
            raise

    def _verify_operation_parent(self, directory_fd, expected_identity):
        opened = os.fstat(directory_fd)
        try:
            lexical = os.stat(
                self.path.parent,
                follow_symlinks=False,
            )
        except FileNotFoundError as error:
            raise ValueError(
                "operation state parent directory changed"
            ) from error
        if stat.S_ISLNK(lexical.st_mode):
            raise ValueError("operation state parent contains a symlink")
        if (
            not stat.S_ISDIR(opened.st_mode)
            or not stat.S_ISDIR(lexical.st_mode)
            or (opened.st_dev, opened.st_ino) != expected_identity
            or (lexical.st_dev, lexical.st_ino) != expected_identity
        ):
            raise ValueError("operation state parent directory changed")

    def _read_state(self, directory_fd, *, missing_ok=False):
        try:
            descriptor = os.open(
                self.path.name,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
                dir_fd=directory_fd,
            )
        except FileNotFoundError:
            if missing_ok:
                return None
            raise
        try:
            before = os.fstat(descriptor)
            if not stat.S_ISREG(before.st_mode):
                raise ValueError("pregame operation state must be a regular file")
            if before.st_size > _MAX_STATE_BYTES:
                raise ValueError("pregame operation state exceeds size limit")
            chunks = []
            total = 0
            while True:
                chunk = os.read(descriptor, 1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > _MAX_STATE_BYTES:
                    raise ValueError(
                        "pregame operation state exceeds size limit"
                    )
                chunks.append(chunk)
            after = os.fstat(descriptor)
            named = os.stat(
                self.path.name,
                dir_fd=directory_fd,
                follow_symlinks=False,
            )
            identity = (before.st_dev, before.st_ino)
            if (
                not stat.S_ISREG(named.st_mode)
                or identity != (after.st_dev, after.st_ino)
                or identity != (named.st_dev, named.st_ino)
                or before.st_size != after.st_size
                or before.st_mtime_ns != after.st_mtime_ns
                or before.st_ctime_ns != after.st_ctime_ns
            ):
                raise ValueError(
                    "pregame operation state changed while being read"
                )
            try:
                payload = json.loads(
                    b"".join(chunks).decode("utf-8"),
                    object_pairs_hook=_unique_object,
                )
            except (UnicodeDecodeError, json.JSONDecodeError) as error:
                raise ValueError(
                    "pregame operation state must be valid JSON"
                ) from error
        finally:
            os.close(descriptor)
        if not isinstance(payload, dict):
            raise ValueError("pregame operation state root must be an object")
        if payload.get("schema_version") != _SCHEMA_VERSION:
            raise ValueError("pregame operation state schema mismatch")
        body = dict(payload)
        checkpoints = tuple(
            StageCheckpoint(**checkpoint)
            for checkpoint in body.pop("checkpoints")
        )
        body.setdefault("generation", 0)
        state = OperationState(checkpoints=checkpoints, **body)
        _validate_state(state)
        return state

    def _commit_state(
        self,
        directory_fd,
        parent_identity,
        state,
        *,
        current_generation,
    ):
        if state.generation != current_generation:
            raise ValueError(
                "stale operation state generation: "
                f"expected {current_generation}, got {state.generation}"
            )
        committed = replace(state, generation=current_generation + 1)
        _validate_state(committed)
        data = canonical_json_bytes(asdict(committed))

        def validate_current_generation():
            current = self._read_state(directory_fd, missing_ok=True)
            observed_generation = (
                current.generation if current is not None else 0
            )
            if observed_generation != current_generation:
                raise ValueError(
                    "stale operation state generation: "
                    f"expected {current_generation}, got "
                    f"{observed_generation}"
                )

        self._replace_bytes(
            directory_fd,
            parent_identity,
            target_name=self.path.name,
            data=data,
            before_replace=_before_state_replace,
            validate_current=validate_current_generation,
        )
        return committed

    def _replace_bytes(
        self,
        directory_fd,
        parent_identity,
        *,
        target_name,
        data,
        before_replace,
        validate_current=None,
    ):
        temporary_name = (
            f".{target_name}.{secrets.token_hex(16)}.tmp"
        )
        temporary_fd = -1
        temporary_identity = None
        try:
            temporary_fd = os.open(
                temporary_name,
                os.O_WRONLY
                | os.O_CREAT
                | os.O_EXCL
                | getattr(os, "O_NOFOLLOW", 0),
                0o600,
                dir_fd=directory_fd,
            )
            view = memoryview(data)
            while view:
                written = os.write(temporary_fd, view)
                if written <= 0:
                    raise OSError("operation write made no progress")
                view = view[written:]
            os.fsync(temporary_fd)
            written_stat = os.fstat(temporary_fd)
            temporary_identity = (
                written_stat.st_dev,
                written_stat.st_ino,
            )
            before_replace(
                directory_fd,
                temporary_name,
                parent_identity,
                temporary_identity,
            )
            self._verify_operation_parent(
                directory_fd, parent_identity
            )
            named_temp = os.stat(
                temporary_name,
                dir_fd=directory_fd,
                follow_symlinks=False,
            )
            if (
                not stat.S_ISREG(named_temp.st_mode)
                or (named_temp.st_dev, named_temp.st_ino)
                != temporary_identity
            ):
                raise ValueError(
                    "operation temporary entry changed"
                )
            if validate_current is not None:
                validate_current()
            try:
                current = os.stat(
                    target_name,
                    dir_fd=directory_fd,
                    follow_symlinks=False,
                )
            except FileNotFoundError:
                current = None
            if current is not None and not stat.S_ISREG(current.st_mode):
                raise ValueError(
                    "operation target must be a regular file"
                )
            os.replace(
                temporary_name,
                target_name,
                src_dir_fd=directory_fd,
                dst_dir_fd=directory_fd,
            )
            temporary_name = None
            os.fsync(directory_fd)
            self._verify_operation_parent(
                directory_fd, parent_identity
            )
        finally:
            if temporary_fd >= 0:
                os.close(temporary_fd)
            if (
                temporary_name is not None
                and temporary_identity is not None
            ):
                try:
                    named = os.stat(
                        temporary_name,
                        dir_fd=directory_fd,
                        follow_symlinks=False,
                    )
                except FileNotFoundError:
                    named = None
                if (
                    named is not None
                    and (named.st_dev, named.st_ino)
                    == temporary_identity
                ):
                    os.unlink(temporary_name, dir_fd=directory_fd)


def timing_summary(state: OperationState, now=None):
    _validate_state(state)
    user_epoch = (
        state.final_request_received_at or state.request_received_at
    )
    started = _aware_datetime(
        user_epoch,
        label=(
            "final_request_received_at"
            if state.final_request_received_at is not None
            else "request_received_at"
        ),
    )
    current = _aware_datetime(now, label="now") if now is not None else None
    if state.published_at is not None:
        ended = _aware_datetime(state.published_at, label="published_at")
    elif current is not None:
        ended = current
    else:
        ended = datetime.now(tz=started.tzinfo)

    external = sum(row.external_wait_seconds for row in state.checkpoints)
    operator = sum(row.operator_wait_seconds for row in state.checkpoints)
    compute = sum(
        row.elapsed_seconds
        - row.external_wait_seconds
        - row.operator_wait_seconds
        for row in state.checkpoints
    )
    return {
        "user_wait_seconds": max(0.0, (ended - started).total_seconds()),
        "external_wait_seconds": external,
        "operator_wait_seconds": operator,
        "compute_seconds": compute,
    }
