from __future__ import annotations

from collections.abc import Mapping
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from copy import deepcopy
from dataclasses import asdict, dataclass, is_dataclass, replace
from datetime import date, datetime
import hashlib
import math
from pathlib import Path
import time
from typing import Any, Protocol

from analysis_tools.model_v2.sources import canonical_json_hash
from analysis_tools.pregame_operations.compiler import (
    CompileInputs,
    VisualSourceFailure,
    compile_operation_sources,
)
from analysis_tools.pregame_operations.contracts import (
    OperationState,
    TimeBudget,
)
from analysis_tools.pregame_operations.report import render_confirmed_report
from analysis_tools.pregame_operations.state import (
    OperationStore,
    timing_summary,
)
from analysis_tools.pregame_operations.visual import (
    assess_visual_readiness,
    build_visual_manifest,
    build_visual_work_queue,
)
from analysis_tools.pregame_pipeline.lineups import (
    diff_lineups,
    normalize_lineup_document,
)
from analysis_tools.pregame_pipeline.orchestrator import (
    KST,
    PipelineOptions,
    RefreshResult,
    finalize_day,
    prepare_day,
)
from analysis_tools.pregame_pipeline.contracts import PipelineIssue
from analysis_tools.pregame_pipeline.prepared_cache import (
    canonical_json_bytes,
    read_strict_json,
)
from analysis_tools.pregame_pipeline.publisher import (
    PublishOptions,
    V1InputRequiredError,
    publish_day,
    verify_checksums,
    verify_publication_binding,
)


_MANIFEST_METADATA = frozenset({"status", "content_hash", "game_ids"})
_VISUAL_PROGRESS_SCHEMA = "pregame-visual-progress.v1"
VISUAL_REFRESH_MAX_WORKERS = 5


class RawVisualProvider(Protocol):
    def fetch_many(
        self,
        player_ids: tuple[str, ...],
        *,
        timeout_seconds: float,
    ) -> dict[str, dict]:
        ...


def _fetch_visual_profiles(
    provider,
    player_ids,
    *,
    timeout_seconds,
    monotonic_clock=time.monotonic,
):
    player_ids = tuple(player_ids)
    fetch_one = getattr(provider, "fetch_one", None)
    if len(player_ids) < 2 or not callable(fetch_one):
        return provider.fetch_many(
            player_ids,
            timeout_seconds=timeout_seconds,
        )

    fetched = {}
    deadline = float(monotonic_clock()) + max(
        0.0, float(timeout_seconds)
    )
    worker_count = min(VISUAL_REFRESH_MAX_WORKERS, len(player_ids))
    executor = ThreadPoolExecutor(max_workers=worker_count)

    def fetch_before_deadline(player_id):
        remaining = deadline - float(monotonic_clock())
        if remaining <= 0:
            raise TimeoutError("Visual refresh deadline exhausted")
        return fetch_one(
            player_id,
            timeout_seconds=remaining,
        )

    futures = {
        executor.submit(fetch_before_deadline, player_id): player_id
        for player_id in player_ids
    }
    pending = set(futures)
    try:
        while pending:
            remaining = deadline - float(monotonic_clock())
            if remaining <= 0:
                break
            done, pending = wait(
                pending,
                timeout=remaining,
                return_when=FIRST_COMPLETED,
            )
            if not done:
                break
            for future in done:
                player_id = futures[future]
                try:
                    profile = future.result()
                except Exception:
                    continue
                if profile is not None:
                    fetched[player_id] = profile
    finally:
        for future in pending:
            future.cancel()
        executor.shutdown(wait=False, cancel_futures=True)
    return fetched


@dataclass(frozen=True)
class OperationOptions:
    repository_root: Path
    game_date: date
    expected_lineups: Path
    confirmed_lineups: Path | None
    v1_capture_root: Path | None
    visual_provider: RawVisualProvider
    compile_inputs: CompileInputs
    candidate_player_game_ids: tuple[
        tuple[str, tuple[str, ...]], ...
    ] = ()
    budget: TimeBudget = TimeBudget()
    clock: Any = lambda: datetime.now(KST)
    monotonic_clock: Any = time.perf_counter


@dataclass(frozen=True)
class OperationResult:
    status: str
    state: OperationState | None
    metrics: dict[str, Any]
    run_id: str | None = None
    staging_root: Path | None = None
    published_root: Path | None = None
    reused_stages: tuple[str, ...] = ()


@dataclass(frozen=True)
class _SourceFailureScope:
    target_ids: tuple[str, ...]
    failures: tuple[VisualSourceFailure, ...]


class _BudgetWindow:
    def __init__(self, budget, clock, *, elapsed_seconds=0.0):
        self.budget = budget
        self.clock = clock
        self.started = float(clock())
        self.deadline = self.started + max(
            0.0,
            budget.absolute_seconds - float(elapsed_seconds),
        )

    def remaining(self):
        return max(0.0, self.deadline - float(self.clock()))

    def timeout(self):
        return min(self.budget.targeted_seconds, self.remaining())

    def payload(self):
        return {
            "absolute_seconds": self.budget.absolute_seconds,
            "remaining_seconds": self.remaining(),
        }


def prepare_operation(options: OperationOptions) -> OperationResult:
    options = _validated_options(options, require_confirmed=False)
    budget = _BudgetWindow(options.budget, options.monotonic_clock)
    store, _state = _store_and_state(options)
    expected = _lineup_snapshot(
        options.expected_lineups,
        game_date=options.game_date,
        phase="EXPECTED",
    )
    _validate_compile_slate(
        options.compile_inputs,
        expected,
        label="prepare",
    )
    operation_hash = _operation_input_hash(
        options,
        expected_path=options.expected_lineups,
        confirmed_path=None,
    )
    manifest, source_failures = _source_manifest(
        options,
        store,
        budget,
        expected=expected,
        final=None,
        input_hash=operation_hash,
    )
    compile_failures = _compile_source_failures(
        source_failures, expected
    )
    if (
        compile_failures
        and _all_games_affected(expected, compile_failures)
    ):
        return _blocked_source_result(
            options,
            store.load(),
            budget,
            target_ids=source_failures.target_ids,
            missing_ids=tuple(
                failure.player_id for failure in compile_failures
            ),
        )
    if budget.remaining() <= 0:
        return _budget_result(options, store, budget, stage="prepare")

    compile_inputs = _compile_inputs_with_manifest(
        options.compile_inputs,
        manifest,
        source_failures=compile_failures,
    )
    compiled = compile_operation_sources(compile_inputs)
    if budget.remaining() <= 0:
        return _budget_result(options, store, budget, stage="prepare")

    payload, reused = _prepare_stage(
        options,
        store,
        budget,
        compiled,
        operation_input_hash=operation_hash,
        source_failures=compile_failures,
    )
    if payload is None:
        return _budget_result(options, store, budget, stage="prepare")
    return _result_from_payload(
        payload,
        state=store.load(),
        budget=budget,
        options=options,
        reused_stages=("prepare",) if reused else (),
    )


def finalize_operation(options: OperationOptions) -> OperationResult:
    options = _validated_options(options, require_confirmed=True)
    return _finalize_operation(options, resumed=False)


def resume_operation(options: OperationOptions) -> OperationResult:
    options = _validated_options(options, require_confirmed=True)
    store = _operation_store(options)
    if not store.path.is_file():
        return _finalize_operation(options, resumed=True)
    store.resume()
    return _finalize_operation(options, resumed=True)


def operation_status(options: OperationOptions) -> OperationResult:
    options = _validated_options(options, require_confirmed=False)
    budget = _BudgetWindow(options.budget, options.monotonic_clock)
    expected = _lineup_snapshot(
        options.expected_lineups,
        game_date=options.game_date,
        phase="EXPECTED",
    )
    snapshot = expected
    confirmed_path = None
    if options.confirmed_lineups is not None:
        snapshot = _lineup_snapshot(
            options.confirmed_lineups,
            game_date=options.game_date,
            phase="FINAL",
        )
        confirmed_path = options.confirmed_lineups
    _validate_compile_slate(
        options.compile_inputs,
        snapshot,
        label="final" if confirmed_path is not None else "prepare",
    )
    operation_hash = _operation_input_hash(
        options,
        expected_path=options.expected_lineups,
        confirmed_path=confirmed_path,
    )
    store = _operation_store(options)
    if not store.path.is_file():
        return OperationResult(
            status="not_started",
            state=None,
            metrics={
                "budget": {
                    "absolute_seconds": options.budget.absolute_seconds,
                    "remaining_seconds": budget.remaining(),
                }
            },
        )
    state = store.load()
    budget = _budget_for_state(options, state)
    analysis = None
    if confirmed_path is not None:
        analysis = _read_matching_result(
            store.path.parent / "analysis-result.json",
            operation_hash,
        )
        reusable_analysis = _read_verified_result(
            store,
            store.path.parent / "analysis-result.json",
            stage="analysis",
            input_hash=operation_hash,
        )
        if budget.remaining() <= 0:
            return _budget_result(
                options, store, budget, stage="analysis"
            )
        if reusable_analysis is not None and options.v1_capture_root is not None:
            v1_hash = _path_hash(options.v1_capture_root)
            if budget.remaining() <= 0:
                return _budget_result(
                    options, store, budget, stage="publish"
                )
            publish_hash = _publish_input_hash(
                reusable_analysis,
                analysis_hash=operation_hash,
                v1_hash=v1_hash,
            )
            if budget.remaining() <= 0:
                return _budget_result(
                    options, store, budget, stage="publish"
                )
            publish = _read_verified_result(
                store,
                store.path.parent / "publish-result.json",
                stage="publish",
                input_hash=publish_hash,
            )
            if budget.remaining() <= 0:
                return _budget_result(
                    options, store, budget, stage="publish"
                )
            publication_valid = (
                publish is not None
                and _publication_is_complete(
                    options, publish, budget=budget
                )
            )
            if budget.remaining() <= 0:
                return _budget_result(
                    options, store, budget, stage="publish"
                )
            if publication_valid:
                return _result_from_payload(
                    publish,
                    state=state,
                    budget=budget,
                    options=options,
                )
        if reusable_analysis is not None:
            awaiting_hash = _awaiting_v1_hash(
                reusable_analysis, operation_hash
            )
            if _has_verified_checkpoint(
                state,
                "awaiting_v1",
                awaiting_hash,
                awaiting_hash,
            ):
                status = "awaiting_v1"
            else:
                status = _operation_status(
                    reusable_analysis["status"]
                )
            analysis = reusable_analysis
        elif analysis is not None:
            status = _operation_status(analysis["status"])
        else:
            status = "partial"
    if budget.remaining() <= 0:
        return _budget_result(
            options,
            store,
            budget,
            stage="analysis" if confirmed_path is not None else "prepare",
        )
    if confirmed_path is None:
        prepare = _read_optional_result(
            store.path.parent / "prepare-result.json"
        )
        if (
            prepare is not None
            and prepare.get("operation_input_hash") == operation_hash
            and _has_verified_checkpoint(
                state,
                "prepare",
                prepare.get("input_hash"),
                canonical_json_hash(_json_value(prepare)),
            )
        ):
            status = "prepared"
            analysis = prepare
        else:
            status = "partial"
        if budget.remaining() <= 0:
            return _budget_result(
                options, store, budget, stage="prepare"
            )
    payload = analysis or {
        "status": status,
        "run_id": None,
        "staging_root": None,
        "metrics": {},
    }
    payload = {**payload, "status": status}
    return _result_from_payload(
        payload,
        state=state,
        budget=budget,
        options=options,
    )


def _finalize_operation(options, *, resumed):
    store, _state = _store_and_state(options)
    state = store.ensure_final_request(
        request_received_at=options.clock()
    )
    budget = _budget_for_state(options, state)
    expected = _lineup_snapshot(
        options.expected_lineups,
        game_date=options.game_date,
        phase="EXPECTED",
    )
    final = _lineup_snapshot(
        options.confirmed_lineups,
        game_date=options.game_date,
        phase="FINAL",
    )
    _validate_compile_slate(
        options.compile_inputs,
        final,
        label="final",
    )
    analysis_hash = _operation_input_hash(
        options,
        expected_path=options.expected_lineups,
        confirmed_path=options.confirmed_lineups,
    )
    analysis_path = store.path.parent / "analysis-result.json"
    payload = _read_verified_result(
        store,
        analysis_path,
        stage="analysis",
        input_hash=analysis_hash,
    )
    if budget.remaining() <= 0:
        return _budget_result(options, store, budget, stage="analysis")
    if (
        payload is not None
        and _operation_status(payload["status"])
        in {"awaiting_v1", "complete"}
    ):
        return _after_analysis(
            options,
            store,
            budget,
            payload,
            analysis_hash=analysis_hash,
            resumed=resumed,
            reused_stages=("analysis",),
        )

    lineup_hash = _file_hash(options.confirmed_lineups)
    lineup_output_hash = canonical_json_hash(_slate_identity(final))
    store.begin("lineup", input_hash=lineup_hash)
    store.complete(
        "lineup",
        input_hash=lineup_hash,
        output_hash=lineup_output_hash,
    )

    manifest, source_failures = _source_manifest(
        options,
        store,
        budget,
        expected=expected,
        final=final,
        input_hash=analysis_hash,
    )
    compile_failures = _compile_source_failures(
        source_failures, final
    )
    if (
        compile_failures
        and _all_games_affected(final, compile_failures)
    ):
        return _blocked_source_result(
            options,
            store.load(),
            budget,
            target_ids=source_failures.target_ids,
            missing_ids=tuple(
                failure.player_id for failure in compile_failures
            ),
        )
    if budget.remaining() <= 0:
        return _budget_result(options, store, budget, stage="analysis")

    compile_inputs = _compile_inputs_with_manifest(
        options.compile_inputs,
        manifest,
        source_failures=compile_failures,
    )
    compiled = compile_operation_sources(compile_inputs)
    if budget.remaining() <= 0:
        return _budget_result(options, store, budget, stage="prepare")

    prepared_payload, _prepare_reused = _prepare_stage(
        options,
        store,
        budget,
        compiled,
        operation_input_hash=analysis_hash,
        source_failures=compile_failures,
    )
    if prepared_payload is None:
        return _budget_result(options, store, budget, stage="prepare")
    if (
        prepared_payload["status"] != "prepared"
        and not compile_failures
    ):
        return _result_from_payload(
            prepared_payload,
            state=store.load(),
            budget=budget,
            options=options,
            resumed=resumed,
        )
    if budget.remaining() <= 0:
        return _budget_result(options, store, budget, stage="analysis")

    store.begin("analysis", input_hash=analysis_hash)
    run = finalize_day(
        _pipeline_options(
            options,
            lineup_path=options.confirmed_lineups,
            budget=budget,
            source_failures=compile_failures,
        )
    )
    if budget.remaining() <= 0:
        return _budget_result(options, store, budget, stage="analysis")
    payload = _pipeline_payload(
        run,
        input_hash=analysis_hash,
        operation_input_hash=analysis_hash,
        compiled_raw_hash=compiled.content_hash,
        compiled_package_hash=compiled.package_hash,
    )
    output_hash = _write_result(store, analysis_path, payload)
    if budget.remaining() <= 0:
        return _budget_result(
            options, store, budget, stage="analysis"
        )
    if _operation_status(run.status) in {"awaiting_v1", "complete"}:
        store.complete(
            "analysis",
            input_hash=analysis_hash,
            output_hash=output_hash,
        )
    else:
        store.fail("analysis", input_hash=analysis_hash)
    return _after_analysis(
        options,
        store,
        budget,
        payload,
        analysis_hash=analysis_hash,
        resumed=resumed,
    )


def _after_analysis(
    options,
    store,
    budget,
    payload,
    *,
    analysis_hash,
    resumed,
    reused_stages=(),
):
    status = _operation_status(payload["status"])
    if status not in {"awaiting_v1", "complete"}:
        return _result_from_payload(
            {**payload, "status": status},
            state=store.load(),
            budget=budget,
            options=options,
            resumed=resumed,
            reused_stages=reused_stages,
        )
    if options.v1_capture_root is None:
        awaiting_hash = _awaiting_v1_hash(payload, analysis_hash)
        state = store.begin("awaiting_v1", input_hash=awaiting_hash)
        return _result_from_payload(
            {**payload, "status": "awaiting_v1"},
            state=state,
            budget=budget,
            options=options,
            resumed=resumed,
            reused_stages=reused_stages,
        )
    awaiting_hash = _awaiting_v1_hash(payload, analysis_hash)
    store.complete_operator_wait(
        "awaiting_v1",
        input_hash=awaiting_hash,
        output_hash=awaiting_hash,
    )
    if budget.remaining() <= 0:
        return _budget_result(options, store, budget, stage="publish")
    return _publish(
        options,
        store,
        budget,
        payload,
        analysis_hash=analysis_hash,
        resumed=resumed,
        reused_stages=reused_stages,
    )


def _publish(
    options,
    store,
    budget,
    analysis,
    *,
    analysis_hash,
    resumed,
    reused_stages,
):
    if budget.remaining() <= 0:
        return _budget_result(options, store, budget, stage="publish")
    v1_hash = _path_hash(options.v1_capture_root)
    if budget.remaining() <= 0:
        return _budget_result(options, store, budget, stage="publish")
    store.begin("v1", input_hash=v1_hash)
    store.complete("v1", input_hash=v1_hash, output_hash=v1_hash)
    publish_hash = _publish_input_hash(
        analysis,
        analysis_hash=analysis_hash,
        v1_hash=v1_hash,
    )
    if budget.remaining() <= 0:
        return _budget_result(options, store, budget, stage="publish")
    publish_path = store.path.parent / "publish-result.json"
    payload = _read_verified_result(
        store,
        publish_path,
        stage="publish",
        input_hash=publish_hash,
    )
    if payload is not None:
        if budget.remaining() <= 0:
            return _budget_result(
                options, store, budget, stage="publish"
            )
        publication_valid = _publication_is_complete(
            options, payload, budget=budget
        )
        if budget.remaining() <= 0:
            return _budget_result(
                options, store, budget, stage="publish"
            )
        if publication_valid:
            return _result_from_payload(
                payload,
                state=store.load(),
                budget=budget,
                options=options,
                resumed=resumed,
                reused_stages=(*reused_stages, "publish"),
            )
    if budget.remaining() <= 0:
        return _budget_result(options, store, budget, stage="publish")
    store.begin("publish", input_hash=publish_hash)
    try:
        published = publish_day(
            PublishOptions(
                repository_root=options.repository_root,
                game_date=options.game_date,
                run_id=analysis["run_id"],
                v1_root=options.v1_capture_root,
                fitted_path=(
                    options.repository_root / "data/fitted/v2-initial.json"
                ),
                config_path=options.repository_root / "config/model_v2.yaml",
                clock=options.clock,
                precomputed_v2_result_path=(
                    Path(analysis["staging_root"])
                    / "v2-output"
                    / options.game_date.isoformat()
                    / "slate.json"
                ),
                report_renderer=render_confirmed_report,
            )
        )
    except V1InputRequiredError:
        store.fail("publish", input_hash=publish_hash)
        return _result_from_payload(
            {**analysis, "status": "awaiting_v1"},
            state=store.load(),
            budget=budget,
            options=options,
            resumed=resumed,
            reused_stages=reused_stages,
        )
    except FileExistsError:
        store.fail("publish", input_hash=publish_hash)
        raise
    if budget.remaining() <= 0:
        return _budget_result(options, store, budget, stage="publish")
    payload = {
        **analysis,
        "status": "complete",
        "input_hash": publish_hash,
        "published_root": str(published.root),
        "checksums": published.checksums,
        "metrics": {
            **analysis.get("metrics", {}),
            "publication_v2_recomputes": 0,
        },
    }
    if not _publication_is_complete(options, payload, budget=budget):
        if budget.remaining() <= 0:
            return _budget_result(
                options, store, budget, stage="publish"
            )
        store.fail("publish", input_hash=publish_hash)
        raise FileExistsError(
            "published output failed immutable validation; "
            "preserve FINAL and retry after explicit recovery"
        )
    if budget.remaining() <= 0:
        return _budget_result(options, store, budget, stage="publish")
    output_hash = _write_result(store, publish_path, payload)
    if budget.remaining() <= 0:
        return _budget_result(options, store, budget, stage="publish")
    state = store.complete(
        "publish",
        input_hash=publish_hash,
        output_hash=output_hash,
    )
    return _result_from_payload(
        payload,
        state=state,
        budget=budget,
        options=options,
        resumed=resumed,
        reused_stages=reused_stages,
    )


def _prepare_stage(
    options,
    store,
    budget,
    compiled,
    *,
    operation_input_hash,
    source_failures=(),
):
    expected_lineup_hash = _file_hash(options.expected_lineups)
    if budget.remaining() <= 0:
        return None, False
    prepare_hash = canonical_json_hash(
        {
            "expected_lineups": expected_lineup_hash,
            "compiled_source_package": compiled.package_hash,
        }
    )
    result_path = store.path.parent / "prepare-result.json"
    payload = _read_verified_result(
        store,
        result_path,
        stage="prepare",
        input_hash=prepare_hash,
    )
    if (
        payload is not None
        and payload.get("status") == "prepared"
        and payload.get("prepare_lineage_hash") == prepare_hash
        and payload.get("expected_lineup_hash") == expected_lineup_hash
        and payload.get("compiled_package_hash") == compiled.package_hash
    ):
        if budget.remaining() <= 0:
            return None, False
        return payload, True
    if budget.remaining() <= 0:
        return None, False

    store.begin("prepare", input_hash=prepare_hash)
    run = prepare_day(
        _pipeline_options(
            options,
            lineup_path=None,
            budget=budget,
            source_failures=source_failures,
        )
    )
    if budget.remaining() <= 0:
        return None, False
    payload = {
        **_pipeline_payload(
            run,
            input_hash=prepare_hash,
            operation_input_hash=operation_input_hash,
            compiled_raw_hash=compiled.content_hash,
            compiled_package_hash=compiled.package_hash,
        ),
        "prepare_lineage_hash": prepare_hash,
        "expected_lineup_hash": expected_lineup_hash,
    }
    output_hash = _write_result(store, result_path, payload)
    if budget.remaining() <= 0:
        return None, False
    if run.status == "prepared":
        store.complete(
            "prepare",
            input_hash=prepare_hash,
            output_hash=output_hash,
        )
    else:
        store.fail("prepare", input_hash=prepare_hash)
    return payload, False


def _publication_is_complete(options, payload, *, budget=None):
    root_value = payload.get("published_root")
    checksums = payload.get("checksums")
    run_id = payload.get("run_id")
    if (
        not isinstance(root_value, str)
        or not isinstance(checksums, dict)
        or not isinstance(run_id, str)
    ):
        return False
    expected = (
        options.repository_root
        / "data"
        / "pregame"
        / options.game_date.isoformat()
        / "final"
    )
    try:
        candidate = Path(root_value).absolute()
        if (
            candidate != expected.absolute()
            or _contains_symlink(
                options.repository_root, expected
            )
        ):
            return False
        root = candidate.resolve(strict=True)
        if root != expected.resolve(strict=True) or not root.is_dir():
            return False
        if not verify_checksums(root):
            return False
        if budget is not None and budget.remaining() <= 0:
            return False
        marker = read_strict_json(
            root / "FINALIZED", label="final publication marker"
        )
        if budget is not None and budget.remaining() <= 0:
            return False
        if (
            set(marker)
            != {
                "schema_version",
                "run_id",
                "game_date",
                "published_at",
            }
            or marker.get("schema_version")
            != "pregame-final-marker.v1"
            or marker.get("run_id") != run_id
            or marker.get("game_date") != options.game_date.isoformat()
            or not isinstance(marker.get("published_at"), str)
        ):
            return False
        published_at = datetime.fromisoformat(marker["published_at"])
        if published_at.utcoffset() is None:
            return False
        pipeline = read_strict_json(
            root / "pipeline-run.json", label="published pipeline run"
        )
        if budget is not None and budget.remaining() <= 0:
            return False
        publication = pipeline.get("publication")
        if (
            pipeline.get("status") != "complete"
            or pipeline.get("run_id") != run_id
            or pipeline.get("game_date") != options.game_date.isoformat()
            or not isinstance(publication, dict)
            or publication.get("immutable_root")
            != f"data/pregame/{options.game_date.isoformat()}/final"
            or publication.get("published_at")
            != marker["published_at"]
        ):
            return False
        if not verify_publication_binding(
            root,
            run_id=run_id,
            game_date=options.game_date,
        ):
            return False
        if budget is not None and budget.remaining() <= 0:
            return False
        declared = _published_checksum_rows(root / "SHA256SUMS")
        if budget is not None and budget.remaining() <= 0:
            return False
        return declared == checksums
    except (OSError, UnicodeError, ValueError):
        return False


def _published_checksum_rows(path):
    rows = {}
    for line in Path(path).read_text(encoding="ascii").splitlines():
        digest, name = line.split("  ", 1)
        if (
            len(digest) != 64
            or any(character not in "0123456789abcdef" for character in digest)
            or not name
            or name in rows
        ):
            raise ValueError("published checksum rows are invalid")
        rows[name] = digest
    return rows


def _contains_symlink(root, path):
    root = Path(root)
    path = Path(path)
    relative = path.relative_to(root)
    current = root
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            return True
    return False


def _source_manifest(
    options,
    store,
    budget,
    *,
    expected,
    final,
    input_hash,
):
    base = options.compile_inputs.visual_manifest
    assess_visual_readiness(base, ())
    relationships = _player_game_ids(expected, final)
    candidates = dict(options.candidate_player_game_ids)
    for player_id, game_ids in candidates.items():
        relationships[player_id] = tuple(
            sorted(set(relationships.get(player_id, ())) | set(game_ids))
        )
    base = _merge_persisted_candidate_profiles(
        store,
        base=base,
        candidate_player_ids=tuple(candidates),
        player_game_ids=relationships,
    )
    _write_candidate_roster(options, store)
    prepare_ids = _player_ids(expected)
    prepare_queue = build_visual_work_queue(
        mode="prepare",
        manifest=base,
        player_game_ids=relationships,
        expected_player_ids=prepare_ids,
        candidate_player_ids=tuple(candidates),
    )
    final_queue = ()
    required_ids = set(prepare_ids) | set(candidates)
    if final is not None:
        delta = diff_lineups(expected, final)
        final_ids = _player_ids(final)
        required_ids = set(final_ids)
        final_queue = build_visual_work_queue(
            mode="final",
            manifest=base,
            player_game_ids=relationships,
            final_player_ids=final_ids,
            added_player_ids=tuple(
                sorted(
                    {
                        player_id
                        for row in delta.games.values()
                        for player_id in row.added_player_ids
                    }
                )
            ),
            starter_changed=any(
                row.starter_changed for row in delta.games.values()
            ),
        )
    target_ids = tuple(
        sorted(
            {
                item.player_id
                for item in (*prepare_queue, *final_queue)
                if item.player_id in required_ids
            }
        )
    )
    stage_hash = canonical_json_hash(
        {
            "operation_input_hash": input_hash,
            "manifest_hash": base["manifest_hash"],
            "target_ids": list(target_ids),
        }
    )
    (
        current,
        player_progress,
        unexpected_provider_keys,
        source_window_started_at,
    ) = _load_visual_progress(
        store,
        stage_hash=stage_hash,
        base=base,
        target_ids=target_ids,
        player_game_ids=relationships,
        retry_limit=options.budget.source_retry_limit,
        source_window_started_at=options.clock().isoformat(),
    )
    if not target_ids:
        store.begin("source_delta", input_hash=stage_hash)
        store.complete(
            "source_delta",
            input_hash=stage_hash,
            output_hash=current["manifest_hash"],
        )
        _write_manifest(store, current)
        _write_source_readiness(
            options,
            store,
            current,
            required_player_ids=required_ids,
        )
        return current, None

    source_deadline = float(options.monotonic_clock()) + min(
        _source_window_remaining(options, source_window_started_at),
        budget.remaining(),
    )
    max_attempts = options.budget.source_retry_limit + 1
    while True:
        missing = tuple(
            player_id
            for player_id in target_ids
            if player_progress[player_id]["status"] != "success"
        )
        if not missing:
            store.begin("source_delta", input_hash=stage_hash)
            store.complete(
                "source_delta",
                input_hash=stage_hash,
                output_hash=current["manifest_hash"],
            )
            _write_manifest(store, current)
            _write_source_readiness(
                options,
                store,
                current,
                required_player_ids=required_ids,
            )
            return current, None
        remaining = tuple(
            player_id
            for player_id in missing
            if player_progress[player_id]["attempt_count"] < max_attempts
        )
        source_remaining = max(
            0.0,
            source_deadline - float(options.monotonic_clock()),
        )
        if (
            not remaining
            or source_remaining <= 0
            or budget.remaining() <= 0
        ):
            break
        is_retry = any(
            player_progress[player_id]["attempt_count"] > 0
            for player_id in remaining
        )
        if is_retry:
            store.begin("source_delta", input_hash=stage_hash)
            store.fail(
                "source_delta",
                input_hash=stage_hash,
                source_retry=True,
            )
        store.begin("source_delta", input_hash=stage_hash)
        for player_id in remaining:
            player_progress[player_id]["attempt_count"] += 1
        _write_visual_progress(
            store,
            stage_hash=stage_hash,
            manifest=current,
            players=player_progress,
            unexpected_provider_keys=unexpected_provider_keys,
            source_window_started_at=source_window_started_at,
        )
        started = options.monotonic_clock()
        fetched = None
        fetch_error = None
        try:
            response = _fetch_visual_profiles(
                options.visual_provider,
                remaining,
                timeout_seconds=min(source_remaining, budget.remaining()),
                monotonic_clock=options.monotonic_clock,
            )
            if (
                float(options.monotonic_clock()) > source_deadline
                or budget.remaining() <= 0
            ):
                raise TimeoutError(
                    "targeted Visual source deadline exhausted"
                )
            if not isinstance(response, Mapping):
                raise TypeError("Visual provider result must be a mapping")
            requested = set(remaining)
            for key in response:
                if key not in requested:
                    label = _provider_key_label(key)
                    if label not in unexpected_provider_keys:
                        unexpected_provider_keys.append(label)
            fetched = response
        except Exception as error:
            fetch_error = error
        _write_visual_progress(
            store,
            stage_hash=stage_hash,
            manifest=current,
            players=player_progress,
            unexpected_provider_keys=unexpected_provider_keys,
            source_window_started_at=source_window_started_at,
        )
        for player_id in remaining:
            try:
                if fetch_error is not None:
                    raise fetch_error
                profile = (
                    fetched.get(player_id)
                    if fetched is not None
                    else None
                )
                if profile is None:
                    raise ValueError("Visual provider omitted player ID")
                candidate = _rebuild_manifest(
                    current,
                    {player_id: profile},
                    player_game_ids=relationships,
                )
                readiness = assess_visual_readiness(
                    candidate, (player_id,)
                )
                if not readiness.ready:
                    raise ValueError(
                        "Visual provider profile is not raw-ready"
                    )
                current = candidate
                player_progress[player_id]["status"] = "success"
            except Exception:
                player_progress[player_id]["failure_count"] += 1
                player_progress[player_id]["status"] = "failed"
            _write_visual_progress(
                store,
                stage_hash=stage_hash,
                manifest=current,
                players=player_progress,
                unexpected_provider_keys=unexpected_provider_keys,
                source_window_started_at=source_window_started_at,
            )
        elapsed = max(
            0.0,
            float(options.monotonic_clock() - started),
        )
        missing = tuple(
            player_id
            for player_id in target_ids
            if player_progress[player_id]["status"] != "success"
        )
        if missing:
            store.fail(
                "source_delta",
                input_hash=stage_hash,
                external_wait_seconds=elapsed,
            )
        else:
            store.complete(
                "source_delta",
                input_hash=stage_hash,
                output_hash=current["manifest_hash"],
                external_wait_seconds=elapsed,
            )

    missing_ids = tuple(
        player_id
        for player_id in target_ids
        if player_progress[player_id]["status"] != "success"
    )
    _write_source_readiness(
        options,
        store,
        current,
        required_player_ids=required_ids,
    )
    return current, _SourceFailureScope(
        target_ids=target_ids,
        failures=tuple(
            VisualSourceFailure(
                player_id=player_id,
                game_ids=relationships[player_id],
                reason="raw_profile_unavailable",
            )
            for player_id in missing_ids
        ),
    )


def _rebuild_manifest(
    manifest,
    fetched,
    *,
    player_game_ids,
):
    assess_visual_readiness(manifest, ())
    profiles = {
        player_id: {
            key: deepcopy(value)
            for key, value in row.items()
            if key not in _MANIFEST_METADATA
        }
        for player_id, row in manifest["players"].items()
    }
    for player_id, profile in fetched.items():
        if not isinstance(player_id, str) or not isinstance(profile, Mapping):
            raise TypeError("Visual provider profiles must be keyed objects")
        profiles[player_id] = deepcopy(dict(profile))
    return build_visual_manifest(
        profiles,
        player_game_ids=player_game_ids,
        game_first_pitches=manifest["game_first_pitches"],
        approved_exclusions=deepcopy(manifest["approved_exclusions"]),
    )


def _merge_persisted_candidate_profiles(
    store,
    *,
    base,
    candidate_player_ids,
    player_game_ids,
):
    path = store.path.parent / "visual-manifest.json"
    if not candidate_player_ids or not path.is_file():
        return base
    persisted = read_strict_json(path, label="persisted Visual manifest")
    assess_visual_readiness(persisted, ())
    fetched = {}
    for player_id in candidate_player_ids:
        row = persisted["players"].get(player_id)
        if row is None or row["status"] != "raw_ready":
            continue
        fetched[player_id] = {
            key: deepcopy(value)
            for key, value in row.items()
            if key not in _MANIFEST_METADATA
        }
    if not fetched:
        return base
    return _rebuild_manifest(
        base,
        fetched,
        player_game_ids=player_game_ids,
    )


def _compile_inputs_with_manifest(
    inputs,
    manifest,
    *,
    source_failures=(),
):
    required = _player_ids(inputs.slate)
    readiness = assess_visual_readiness(manifest, required)
    failure_ids = {
        failure.player_id for failure in source_failures
    }
    missing = set(
        (*readiness.weighted_only_ids, *readiness.missing_ids)
    )
    undeclared = sorted(missing - failure_ids)
    if undeclared:
        raise ValueError(
            f"raw Visual profile unavailable: {undeclared[0]}"
        )
    return replace(
        inputs,
        visual_manifest=manifest,
        reliable_player_ids=readiness.raw_ready_ids,
        visual_source_failures=tuple(source_failures),
    )


def _compile_source_failures(scope, slate):
    if scope is None:
        return ()
    player_ids = set(_player_ids(slate))
    return tuple(
        failure
        for failure in scope.failures
        if failure.player_id in player_ids
    )


def _all_games_affected(slate, failures):
    affected = {
        game_id
        for failure in failures
        for game_id in failure.game_ids
    }
    return affected == {game.game_id for game in slate.games}


def _validated_options(options, *, require_confirmed):
    if not isinstance(options, OperationOptions):
        raise TypeError("options must be OperationOptions")
    if type(options.game_date) is not date:
        raise TypeError("game_date must be exactly date")
    if not isinstance(options.compile_inputs, CompileInputs):
        raise TypeError("compile_inputs must be CompileInputs")
    root = Path(options.repository_root).resolve(strict=True)
    if not root.is_dir():
        raise ValueError("repository_root must be a directory")
    if Path(options.compile_inputs.repository_root).resolve() != root:
        raise ValueError("compile_inputs repository_root mismatch")
    if options.compile_inputs.game_date != options.game_date:
        raise ValueError("compile_inputs game_date mismatch")
    if options.compile_inputs.slate.game_date != options.game_date:
        raise ValueError("compile_inputs slate game_date mismatch")
    if require_confirmed and options.confirmed_lineups is None:
        raise ValueError("confirmed_lineups is required")
    if not callable(options.clock) or not callable(options.monotonic_clock):
        raise ValueError("operation clocks must be callable")
    if not callable(getattr(options.visual_provider, "fetch_many", None)):
        raise TypeError("visual_provider must define fetch_many")
    _validate_budget(options.budget)
    v1_capture_root = None
    if options.v1_capture_root is not None:
        candidate = Path(options.v1_capture_root)
        if candidate.is_symlink():
            raise ValueError("v1_capture_root must be a directory")
        try:
            v1_capture_root = candidate.resolve(strict=True)
        except OSError as error:
            raise ValueError(
                "v1_capture_root must be a directory"
            ) from error
        if not v1_capture_root.is_dir():
            raise ValueError("v1_capture_root must be a directory")
    return replace(
        options,
        repository_root=root,
        expected_lineups=Path(options.expected_lineups),
        confirmed_lineups=(
            Path(options.confirmed_lineups)
            if options.confirmed_lineups is not None
            else None
        ),
        v1_capture_root=(
            Path(options.v1_capture_root)
            if v1_capture_root is not None
            else None
        ),
    )


def _validate_budget(budget):
    if not isinstance(budget, TimeBudget):
        raise TypeError("budget must be TimeBudget")
    for field in (
        "normal_seconds",
        "targeted_seconds",
        "targeted_source_seconds",
        "absolute_seconds",
    ):
        value = float(getattr(budget, field))
        if not math.isfinite(value) or value <= 0:
            raise ValueError(f"budget {field} must be finite and positive")
    for field, cap in (
        ("normal_seconds", 300.0),
        ("targeted_seconds", 480.0),
        ("targeted_source_seconds", 90.0),
        ("absolute_seconds", 600.0),
    ):
        if float(getattr(budget, field)) > cap:
            raise ValueError(f"budget {field} exceeds {cap:g}-second cap")
    if (
        type(budget.source_retry_limit) is not int
        or not 0 <= budget.source_retry_limit <= 1
    ):
        raise ValueError("source_retry_limit must be 0 or 1")


def _validate_compile_slate(inputs, snapshot, *, label):
    if inputs.game_date != snapshot.game_date:
        raise ValueError(f"compile_inputs game_date does not match {label}")
    if _slate_identity(inputs.slate) != _slate_identity(snapshot):
        raise ValueError(
            f"compile_inputs slate does not match {label} lineup snapshot"
        )


def _slate_identity(slate):
    return {
        "game_date": slate.game_date.isoformat(),
        "phase": slate.phase,
        "captured_at": slate.captured_at.isoformat(),
        "games": [
            {
                "game_id": game.game_id,
                "away": _team_identity(game.away),
                "home": _team_identity(game.home),
                "away_starter": asdict(game.away_starter),
                "home_starter": asdict(game.home_starter),
                "scheduled_first_pitch": (
                    game.scheduled_first_pitch.isoformat()
                    if game.scheduled_first_pitch is not None
                    else None
                ),
                "venue": game.venue,
            }
            for game in sorted(slate.games, key=lambda row: row.game_id)
        ],
    }


def _team_identity(team):
    return {
        "team_id": team.team_id,
        "name": team.team_name,
        "final_lineup": team.final_lineup,
        "players": [
            {
                "slot": player.slot,
                "player_id": player.player_id,
                "name": player.name,
                "position": player.position,
                "bats": player.bats,
            }
            for player in team.players
        ],
    }


def _lineup_snapshot(path, *, game_date, phase):
    document = read_strict_json(Path(path), label=f"{phase} lineup")
    return normalize_lineup_document(
        document,
        game_date=game_date,
        phase=phase,
    )


def _player_ids(slate):
    return tuple(
        sorted(
            {
                player.player_id
                for game in slate.games
                for team in (game.away, game.home)
                for player in team.players
            }
        )
    )


def _player_game_ids(*slates):
    rows = {}
    for slate in slates:
        if slate is None:
            continue
        for game in slate.games:
            for team in (game.away, game.home):
                for player in team.players:
                    rows.setdefault(player.player_id, set()).add(game.game_id)
    return {
        player_id: tuple(sorted(game_ids))
        for player_id, game_ids in rows.items()
    }


def _operation_input_hash(
    options,
    *,
    expected_path,
    confirmed_path,
):
    return canonical_json_hash(
        {
            "compile_inputs": _json_value(options.compile_inputs),
            "candidate_player_game_ids": _json_value(
                options.candidate_player_game_ids
            ),
            "expected_lineups": _file_hash(expected_path),
            "confirmed_lineups": (
                _file_hash(confirmed_path)
                if confirmed_path is not None
                else None
            ),
        }
    )


def _json_value(value):
    if is_dataclass(value):
        return _json_value(asdict(value))
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if type(value) is date:
        return value.isoformat()
    if isinstance(value, Mapping):
        return {
            str(key): _json_value(item)
            for key, item in value.items()
        }
    if isinstance(value, (tuple, list)):
        return [_json_value(item) for item in value]
    return value


def _file_hash(path):
    path = Path(path)
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def _path_hash(path):
    root = Path(path).resolve(strict=True)
    if not root.is_dir():
        raise ValueError("v1_capture_root must be a directory")
    rows = []
    for candidate in sorted(root.rglob("*")):
        if candidate.is_symlink():
            raise ValueError("V1 path must not contain symlinks")
        if candidate.is_file():
            rows.append(
                {
                    "path": candidate.relative_to(root).as_posix(),
                    "content_hash": _file_hash(candidate),
                }
            )
    return canonical_json_hash(rows)


def _pipeline_options(
    options,
    *,
    lineup_path,
    budget,
    source_failures=(),
):
    return PipelineOptions(
        repository_root=options.repository_root,
        game_date=options.game_date,
        lineup_path=lineup_path,
        expected_lineup_path=options.expected_lineups,
        v1_root=options.v1_capture_root,
        fitted_path=options.repository_root / "data/fitted/v2-initial.json",
        config_path=options.repository_root / "config/model_v2.yaml",
        verify_full_recompute=True,
        max_cold_seconds=min(
            options.budget.normal_seconds,
            budget.remaining(),
        ),
        clock=options.clock,
        monotonic_clock=options.monotonic_clock,
        targeted_refresher=(
            _OperationSourceFailureRefresher(source_failures)
            if source_failures
            else None
        ),
    )


def _operation_store(options):
    return OperationStore(
        options.repository_root,
        options.game_date,
        clock=options.clock,
        monotonic_clock=options.monotonic_clock,
    )


def _store_and_state(options):
    store = _operation_store(options)
    if store.path.is_file():
        return store, store.load()
    return store, store.start(request_received_at=options.clock())


def _budget_for_state(options, state):
    epoch = state.final_request_received_at
    if epoch is None:
        return _BudgetWindow(options.budget, options.monotonic_clock)
    started = datetime.fromisoformat(epoch)
    now = options.clock()
    elapsed = max(0.0, (now - started).total_seconds())
    return _BudgetWindow(
        options.budget,
        options.monotonic_clock,
        elapsed_seconds=elapsed,
    )


def _pipeline_payload(
    run,
    *,
    input_hash,
    operation_input_hash,
    compiled_raw_hash,
    compiled_package_hash,
):
    return {
        "status": run.status,
        "input_hash": input_hash,
        "operation_input_hash": operation_input_hash,
        "compiled_hash": compiled_raw_hash,
        "compiled_raw_response_hash": compiled_raw_hash,
        "compiled_package_hash": compiled_package_hash,
        "run_id": run.run_id,
        "staging_root": str(run.staging_root),
        "metrics": deepcopy(run.metrics),
        "games": deepcopy(run.games),
        "counts": deepcopy(run.counts),
        "parity": deepcopy(run.parity),
        "v2_counts": deepcopy(run.v2_counts),
        "generated_at": run.generated_at,
    }


def _write_result(store, path, payload):
    serialized = _json_value(payload)
    store.write_artifact(
        Path(path).name,
        canonical_json_bytes(serialized),
    )
    return canonical_json_hash(serialized)


def _write_manifest(store, manifest):
    store.write_artifact(
        "visual-manifest.json",
        canonical_json_bytes(manifest),
    )


def _write_candidate_roster(options, store):
    body = {
        "schema_version": "pregame-candidate-roster.v1",
        "game_date": options.game_date.isoformat(),
        "players": [
            {"player_id": player_id, "game_ids": list(game_ids)}
            for player_id, game_ids in options.candidate_player_game_ids
        ],
    }
    store.write_artifact(
        "candidate-roster.json",
        canonical_json_bytes(
            {**body, "roster_hash": canonical_json_hash(body)}
        ),
    )


def _write_source_readiness(
    options,
    store,
    manifest,
    *,
    required_player_ids,
):
    readiness = assess_visual_readiness(manifest, required_player_ids)
    body = {
        "schema_version": "pregame-source-readiness.v1",
        "game_date": options.game_date.isoformat(),
        "manifest_hash": manifest["manifest_hash"],
        "required_player_ids": list(readiness.required_ids),
        "raw_ready_ids": list(readiness.raw_ready_ids),
        "approved_exclusion_ids": list(
            readiness.approved_exclusion_ids
        ),
        "weighted_only_ids": list(readiness.weighted_only_ids),
        "missing_ids": list(readiness.missing_ids),
        "ready": readiness.ready,
    }
    store.write_artifact(
        "source-readiness.json",
        canonical_json_bytes(
            {**body, "readiness_hash": canonical_json_hash(body)}
        ),
    )


def _visual_progress_path(store):
    return store.path.parent / "visual-progress.json"


def _load_visual_progress(
    store,
    *,
    stage_hash,
    base,
    target_ids,
    player_game_ids,
    retry_limit,
    source_window_started_at,
):
    path = _visual_progress_path(store)
    if path.is_file():
        payload = read_strict_json(path, label="Visual progress")
        if payload.get("input_hash") == stage_hash:
            if payload.get("schema_version") != _VISUAL_PROGRESS_SCHEMA:
                raise ValueError("Visual progress schema mismatch")
            manifest = payload.get("manifest")
            players = payload.get("players")
            unexpected_provider_keys = payload.get(
                "unexpected_provider_keys", []
            )
            assess_visual_readiness(manifest, ())
            if not isinstance(players, dict) or set(players) != set(
                target_ids
            ):
                raise ValueError("Visual progress player set mismatch")
            if (
                not isinstance(unexpected_provider_keys, list)
                or len(unexpected_provider_keys)
                != len(set(unexpected_provider_keys))
                or not all(
                    isinstance(value, str) and value
                    for value in unexpected_provider_keys
                )
            ):
                raise ValueError(
                    "Visual progress provider key report is invalid"
                )
            maximum = retry_limit + 1
            for player_id, row in players.items():
                if (
                    not isinstance(row, dict)
                    or row.get("status")
                    not in {"pending", "failed", "success"}
                    or type(row.get("attempt_count")) is not int
                    or not 0 <= row["attempt_count"] <= maximum
                    or type(row.get("failure_count")) is not int
                    or not 0 <= row["failure_count"] <= row["attempt_count"]
                ):
                    raise ValueError("Visual progress retry state is invalid")
                if (
                    row["status"] == "success"
                    and not assess_visual_readiness(
                        manifest, (player_id,)
                    ).ready
                ):
                    raise ValueError(
                        "Visual progress success is not raw-ready"
                    )
            persisted_started_at = payload.get(
                "source_window_started_at"
            )
            if persisted_started_at is None:
                if any(
                    row["attempt_count"] > 0
                    for row in players.values()
                ):
                    source_window_started_at = None
            else:
                _source_window_timestamp(persisted_started_at)
                source_window_started_at = persisted_started_at
            return (
                manifest,
                deepcopy(players),
                list(unexpected_provider_keys),
                source_window_started_at,
            )
    manifest = _rebuild_manifest(
        base,
        {},
        player_game_ids=player_game_ids,
    )
    players = {
        player_id: {
            "status": (
                "success"
                if assess_visual_readiness(
                    manifest, (player_id,)
                ).ready
                else "pending"
            ),
            "attempt_count": 0,
            "failure_count": 0,
        }
        for player_id in target_ids
    }
    _write_visual_progress(
        store,
        stage_hash=stage_hash,
        manifest=manifest,
        players=players,
        unexpected_provider_keys=[],
        source_window_started_at=source_window_started_at,
    )
    return manifest, players, [], source_window_started_at


def _write_visual_progress(
    store,
    *,
    stage_hash,
    manifest,
    players,
    unexpected_provider_keys,
    source_window_started_at,
):
    store.write_artifact(
        _visual_progress_path(store).name,
        canonical_json_bytes(
            {
                "schema_version": _VISUAL_PROGRESS_SCHEMA,
                "input_hash": stage_hash,
                "source_window_started_at": source_window_started_at,
                "manifest": manifest,
                "players": players,
                "unexpected_provider_keys": sorted(
                    unexpected_provider_keys
                ),
            }
        ),
    )


def _source_window_timestamp(value):
    if not isinstance(value, str):
        raise ValueError("Visual progress source window timestamp is invalid")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as error:
        raise ValueError(
            "Visual progress source window timestamp is invalid"
        ) from error
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(
            "Visual progress source window timestamp must be aware"
        )
    return parsed


def _source_window_remaining(options, started_at):
    if started_at is None:
        return 0.0
    started = _source_window_timestamp(started_at)
    now = options.clock()
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("operation clock must return an aware datetime")
    if now < started:
        return 0.0
    elapsed = (now - started).total_seconds()
    return max(
        0.0,
        options.budget.targeted_source_seconds - elapsed,
    )


def _provider_key_label(value):
    if isinstance(value, str):
        return value
    return f"{type(value).__name__}:{value!r}"


def _read_matching_result(path, input_hash):
    payload = _read_optional_result(path)
    if payload is None or payload.get("input_hash") != input_hash:
        return None
    return payload


def _read_verified_result(store, path, *, stage, input_hash):
    payload = _read_matching_result(path, input_hash)
    if payload is None:
        return None
    output_hash = canonical_json_hash(_json_value(payload))
    if not _has_verified_checkpoint(
        store.load(), stage, input_hash, output_hash
    ):
        return None
    return payload


def _has_verified_checkpoint(
    state,
    stage,
    input_hash,
    output_hash,
):
    if not isinstance(input_hash, str) or not isinstance(output_hash, str):
        return False
    return any(
        row.stage == stage
        and row.status == "complete"
        and row.input_hash == input_hash
        and row.output_hash == output_hash
        for row in reversed(state.checkpoints)
    )


def _awaiting_v1_hash(analysis, analysis_hash):
    return canonical_json_hash(
        {
            "analysis_input_hash": analysis_hash,
            "analysis_output_hash": canonical_json_hash(
                _json_value(analysis)
            ),
            "run_id": analysis["run_id"],
        }
    )


def _publish_input_hash(analysis, *, analysis_hash, v1_hash):
    return canonical_json_hash(
        {
            "analysis_input_hash": analysis_hash,
            "analysis_output_hash": canonical_json_hash(
                _json_value(analysis)
            ),
            "run_id": analysis["run_id"],
            "v1_hash": v1_hash,
        }
    )


def _read_optional_result(path):
    path = Path(path)
    if not path.is_file():
        return None
    return read_strict_json(path, label=path.name)


def _result_from_payload(
    payload,
    *,
    state,
    budget,
    options,
    resumed=False,
    reused_stages=(),
):
    metrics = deepcopy(payload.get("metrics", {}))
    metrics["games"] = deepcopy(payload.get("games", {}))
    metrics["counts"] = deepcopy(payload.get("counts", {}))
    metrics.update(timing_summary(state, now=options.clock()))
    if budget is None:
        elapsed = metrics["user_wait_seconds"]
        budget_payload = {
            "absolute_seconds": options.budget.absolute_seconds,
            "remaining_seconds": max(
                0.0,
                options.budget.absolute_seconds - elapsed,
            ),
        }
    else:
        budget_payload = budget.payload()
    metrics["budget"] = budget_payload
    if resumed:
        metrics["v2_recomputes_after_resume"] = (
            0
            if "analysis" in reused_stages
            else int(metrics.get("v2_baseball_recomputes", 0))
        )
    return OperationResult(
        status=payload["status"],
        state=state,
        metrics=metrics,
        run_id=payload.get("run_id"),
        staging_root=(
            Path(payload["staging_root"])
            if payload.get("staging_root")
            else None
        ),
        published_root=(
            Path(payload["published_root"])
            if payload.get("published_root")
            else None
        ),
        reused_stages=tuple(reused_stages),
    )


class _OperationSourceFailureRefresher:
    def __init__(self, failures):
        self.failures = tuple(failures)

    def refresh(
        self,
        *,
        source_kind,
        game_ids,
        player_ids,
        timeout_seconds=None,
    ):
        if source_kind != "visual_batter":
            return RefreshResult((), ())
        game_scope = set(game_ids)
        player_scope = set(player_ids)
        issues = []
        for failure in self.failures:
            if failure.player_id not in player_scope:
                continue
            for game_id in failure.game_ids:
                if game_id not in game_scope:
                    continue
                issues.append(
                    PipelineIssue(
                        stage="visual_batter_delta",
                        game_id=game_id,
                        player_id=failure.player_id,
                        reason=failure.reason,
                        retry="operator_source_session",
                        quality_impact=(
                            "blocked_missing_visual_source"
                        ),
                    )
                )
        return RefreshResult((), tuple(issues))


def _blocked_source_result(
    options,
    state,
    budget,
    *,
    target_ids,
    missing_ids,
):
    metrics = timing_summary(state, now=options.clock())
    metrics.update(
        {
            "targeted_player_ids": list(target_ids),
            "missing_player_ids": list(missing_ids),
            "budget": budget.payload(),
        }
    )
    status = (
        "partial"
        if len(missing_ids) < len(target_ids)
        else "blocked"
    )
    return OperationResult(status, state, metrics)


def _budget_result(options, store, budget, *, stage):
    state = store.load()
    if not _has_complete_stage(state, stage):
        input_hash = canonical_json_hash(
            {
                "stage": stage,
                "reason": "absolute_budget_exceeded",
            }
        )
        store.begin(stage, input_hash=input_hash)
        state = store.fail(stage, input_hash=input_hash)
    status = (
        "partial"
        if any(row.status == "complete" for row in state.checkpoints)
        else "blocked"
    )
    metrics = timing_summary(state, now=options.clock())
    metrics["budget"] = budget.payload()
    metrics["budget"]["exceeded_stage"] = stage
    return OperationResult(status, state, metrics)


def _operation_status(pipeline_status):
    if pipeline_status == "v1_input_required":
        return "awaiting_v1"
    return pipeline_status


def _has_complete_stage(state, stage):
    return any(
        row.stage == stage and row.status == "complete"
        for row in state.checkpoints
    )
