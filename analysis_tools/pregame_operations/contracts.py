from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class TimeBudget:
    normal_seconds: float = 300.0
    targeted_seconds: float = 480.0
    targeted_source_seconds: float = 90.0
    absolute_seconds: float = 600.0
    source_retry_limit: int = 1


@dataclass(frozen=True)
class StageCheckpoint:
    stage: str
    status: str
    started_at: str
    ended_at: str | None
    input_hash: str
    output_hash: str | None
    elapsed_seconds: float
    external_wait_seconds: float = 0.0
    operator_wait_seconds: float = 0.0


@dataclass(frozen=True)
class OperationState:
    schema_version: str
    game_date: str
    request_received_at: str
    lineup_captured_at: str | None
    prepare_ready_at: str | None
    analysis_ready_at: str | None
    v1_received_at: str | None
    published_at: str | None
    resume_count: int
    source_retry_count: int
    checkpoints: tuple[StageCheckpoint, ...]
    final_request_received_at: str | None = None
    generation: int = 0
