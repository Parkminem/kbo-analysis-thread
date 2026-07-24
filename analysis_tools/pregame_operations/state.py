from __future__ import annotations

from dataclasses import asdict, replace
from datetime import datetime
import math
from pathlib import Path
import time

from analysis_tools.pregame_pipeline.prepared_cache import (
    atomic_replace,
    canonical_json_bytes,
    read_strict_json,
)

from .contracts import OperationState, StageCheckpoint


_SCHEMA_VERSION = "pregame-operation.v1"
_MILESTONE_FIELDS = {
    "lineup": "lineup_captured_at",
    "prepare": "prepare_ready_at",
    "analysis": "analysis_ready_at",
    "v1": "v1_received_at",
    "publish": "published_at",
}
_STATE_TIMESTAMP_FIELDS = (
    "request_received_at",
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


class OperationStore:
    def __init__(
        self,
        repository_root,
        game_date,
        *,
        clock,
        monotonic_clock=time.perf_counter,
    ):
        self.path = (
            Path(repository_root)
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
        self.write(state)
        return state

    def begin(self, stage, *, input_hash) -> OperationState:
        state = self.load()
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
        started = self._now().isoformat()
        self._active[stage] = (input_hash, started, self.monotonic_clock())
        checkpoint = StageCheckpoint(
            stage=stage,
            status="running",
            started_at=started,
            ended_at=None,
            input_hash=input_hash,
            output_hash=None,
            elapsed_seconds=0.0,
        )
        state = _with_checkpoint(state, checkpoint)
        self.write(state)
        return state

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
        state = self.load()
        existing = _latest_checkpoint(state, stage)
        if (
            existing is not None
            and existing.status == "complete"
            and existing.input_hash == input_hash
            and existing.output_hash == output_hash
        ):
            return state
        started_at, elapsed = self._stage_timing(
            stage, input_hash=input_hash, ended=ended, existing=existing
        )
        checkpoint = StageCheckpoint(
            stage=stage,
            status="complete",
            started_at=started_at,
            ended_at=ended.isoformat(),
            input_hash=input_hash,
            output_hash=output_hash,
            elapsed_seconds=elapsed,
            external_wait_seconds=_nonnegative_seconds(
                external_wait_seconds, label="external_wait_seconds"
            ),
            operator_wait_seconds=_nonnegative_seconds(
                operator_wait_seconds, label="operator_wait_seconds"
            ),
        )
        _validate_checkpoint_timing(checkpoint)
        state = _with_checkpoint(state, checkpoint)
        milestone = _MILESTONE_FIELDS.get(stage)
        if milestone is not None:
            state = replace(state, **{milestone: ended.isoformat()})
        self._active.pop(stage, None)
        self.write(state)
        return state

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
        state = self.load()
        existing = _latest_checkpoint(state, stage)
        if existing is not None and existing.status == "complete":
            checkpoint_state = state
        else:
            started_at, elapsed = self._stage_timing(
                stage, input_hash=input_hash, ended=ended, existing=existing
            )
            checkpoint = StageCheckpoint(
                stage=stage,
                status="failed",
                started_at=started_at,
                ended_at=ended.isoformat(),
                input_hash=input_hash,
                output_hash=None,
                elapsed_seconds=elapsed,
                external_wait_seconds=_nonnegative_seconds(
                    external_wait_seconds, label="external_wait_seconds"
                ),
                operator_wait_seconds=_nonnegative_seconds(
                    operator_wait_seconds, label="operator_wait_seconds"
                ),
            )
            _validate_checkpoint_timing(checkpoint)
            checkpoint_state = _with_checkpoint(state, checkpoint)
        self._active.pop(stage, None)
        updated = replace(
            checkpoint_state,
            source_retry_count=(
                checkpoint_state.source_retry_count + int(bool(source_retry))
            ),
        )
        self.write(updated)
        return updated

    def resume(self) -> OperationState:
        self._now()
        state = self.load()
        self._active.clear()
        updated = replace(state, resume_count=state.resume_count + 1)
        self.write(updated)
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
        payload = read_strict_json(self.path, label="pregame operation state")
        if payload.get("schema_version") != _SCHEMA_VERSION:
            raise ValueError("pregame operation state schema mismatch")
        checkpoints = tuple(
            StageCheckpoint(**checkpoint)
            for checkpoint in payload.pop("checkpoints")
        )
        state = OperationState(checkpoints=checkpoints, **payload)
        _validate_state(state)
        return state

    def write(self, state):
        _validate_state(state)
        atomic_replace(self.path, canonical_json_bytes(asdict(state)))


def timing_summary(state: OperationState, now=None):
    _validate_state(state)
    started = _aware_datetime(
        state.request_received_at, label="request_received_at"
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
