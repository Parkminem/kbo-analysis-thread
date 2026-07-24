from __future__ import annotations

from collections.abc import Mapping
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
    compile_operation_sources,
)
from analysis_tools.pregame_operations.contracts import (
    OperationState,
    TimeBudget,
)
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
    finalize_day,
    prepare_day,
)
from analysis_tools.pregame_pipeline.prepared_cache import (
    atomic_replace,
    canonical_json_bytes,
    read_strict_json,
)
from analysis_tools.pregame_pipeline.publisher import (
    PublishOptions,
    V1InputRequiredError,
    publish_day,
)


_MANIFEST_METADATA = frozenset({"status", "content_hash", "game_ids"})


class RawVisualProvider(Protocol):
    def fetch_many(
        self,
        player_ids: tuple[str, ...],
        *,
        timeout_seconds: float,
    ) -> dict[str, dict]:
        ...


@dataclass(frozen=True)
class OperationOptions:
    repository_root: Path
    game_date: date
    expected_lineups: Path
    confirmed_lineups: Path | None
    v1_slate: Path | None
    visual_provider: RawVisualProvider
    compile_inputs: CompileInputs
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


class _BudgetWindow:
    def __init__(self, budget, clock):
        self.budget = budget
        self.clock = clock
        self.started = float(clock())
        self.deadline = self.started + budget.absolute_seconds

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
    store, state = _store_and_state(options)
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
    result_path = store.path.parent / "prepare-result.json"
    if store.can_reuse("prepare", operation_hash):
        payload = _read_matching_result(result_path, operation_hash)
        if payload is not None:
            return _result_from_payload(
                payload,
                state=store.load(),
                budget=budget,
                options=options,
                reused_stages=("prepare",),
            )

    manifest, source_result = _source_manifest(
        options,
        store,
        budget,
        expected=expected,
        final=None,
        input_hash=operation_hash,
    )
    if source_result is not None:
        return source_result
    if budget.remaining() <= 0:
        return _budget_result(options, store, budget, stage="prepare")

    compile_inputs = _compile_inputs_with_manifest(
        options.compile_inputs,
        manifest,
    )
    compiled = compile_operation_sources(compile_inputs)
    if budget.remaining() <= 0:
        return _budget_result(options, store, budget, stage="prepare")

    store.begin("prepare", input_hash=operation_hash)
    run = prepare_day(
        _pipeline_options(
            options,
            lineup_path=None,
            budget=budget,
        )
    )
    payload = _pipeline_payload(
        run,
        input_hash=operation_hash,
        compiled_hash=compiled.content_hash,
    )
    output_hash = _write_result(result_path, payload)
    state = store.complete(
        "prepare",
        input_hash=operation_hash,
        output_hash=output_hash,
    )
    return _result_from_payload(
        payload,
        state=state,
        budget=budget,
        options=options,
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
    store = _operation_store(options)
    if not store.path.is_file():
        return OperationResult(
            status="not_started",
            state=None,
            metrics={
                "budget": {
                    "absolute_seconds": options.budget.absolute_seconds,
                    "remaining_seconds": options.budget.absolute_seconds,
                }
            },
        )
    state = store.load()
    publish = _read_optional_result(store.path.parent / "publish-result.json")
    if publish is not None and _has_complete_stage(state, "publish"):
        return _result_from_payload(
            publish,
            state=state,
            budget=None,
            options=options,
        )
    analysis = _read_optional_result(
        store.path.parent / "analysis-result.json"
    )
    if _has_complete_stage(state, "awaiting_v1"):
        status = "awaiting_v1"
    elif analysis is not None and _has_complete_stage(state, "analysis"):
        status = _operation_status(analysis["status"])
    elif _has_complete_stage(state, "prepare"):
        status = "prepared"
    elif any(row.status == "failed" for row in state.checkpoints):
        status = "blocked"
    else:
        status = "partial"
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
        budget=None,
        options=options,
    )


def _finalize_operation(options, *, resumed):
    budget = _BudgetWindow(options.budget, options.monotonic_clock)
    store, _state = _store_and_state(options)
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
    if store.can_reuse("analysis", analysis_hash):
        payload = _read_matching_result(analysis_path, analysis_hash)
        if payload is not None:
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

    manifest, source_result = _source_manifest(
        options,
        store,
        budget,
        expected=expected,
        final=final,
        input_hash=analysis_hash,
    )
    if source_result is not None:
        return source_result
    if budget.remaining() <= 0:
        return _budget_result(options, store, budget, stage="analysis")

    compile_inputs = _compile_inputs_with_manifest(
        options.compile_inputs,
        manifest,
    )
    compiled = compile_operation_sources(compile_inputs)
    if budget.remaining() <= 0:
        return _budget_result(options, store, budget, stage="prepare")

    prepare_hash = canonical_json_hash(
        {
            "expected_lineups": _file_hash(options.expected_lineups),
            "compiled_sources": compiled.content_hash,
        }
    )
    if not store.can_reuse("prepare", prepare_hash):
        store.begin("prepare", input_hash=prepare_hash)
        prepared = prepare_day(
            _pipeline_options(
                options,
                lineup_path=None,
                budget=budget,
            )
        )
        store.complete(
            "prepare",
            input_hash=prepare_hash,
            output_hash=canonical_json_hash(
                {
                    "run_id": prepared.run_id,
                    "status": prepared.status,
                }
            ),
        )
    if budget.remaining() <= 0:
        return _budget_result(options, store, budget, stage="analysis")

    store.begin("analysis", input_hash=analysis_hash)
    run = finalize_day(
        _pipeline_options(
            options,
            lineup_path=options.confirmed_lineups,
            budget=budget,
        )
    )
    payload = _pipeline_payload(
        run,
        input_hash=analysis_hash,
        compiled_hash=compiled.content_hash,
    )
    output_hash = _write_result(analysis_path, payload)
    store.complete(
        "analysis",
        input_hash=analysis_hash,
        output_hash=output_hash,
    )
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
    if options.v1_slate is None:
        awaiting_hash = canonical_json_hash(
            {"analysis_input_hash": analysis_hash, "run_id": payload["run_id"]}
        )
        store.begin("awaiting_v1", input_hash=awaiting_hash)
        state = store.complete(
            "awaiting_v1",
            input_hash=awaiting_hash,
            output_hash=awaiting_hash,
        )
        return _result_from_payload(
            {**payload, "status": "awaiting_v1"},
            state=state,
            budget=budget,
            options=options,
            resumed=resumed,
            reused_stages=reused_stages,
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
    v1_hash = _path_hash(options.v1_slate)
    store.begin("v1", input_hash=v1_hash)
    store.complete("v1", input_hash=v1_hash, output_hash=v1_hash)
    publish_hash = canonical_json_hash(
        {
            "analysis_input_hash": analysis_hash,
            "run_id": analysis["run_id"],
            "v1_hash": v1_hash,
        }
    )
    publish_path = store.path.parent / "publish-result.json"
    if store.can_reuse("publish", publish_hash):
        payload = _read_matching_result(publish_path, publish_hash)
        if payload is not None:
            return _result_from_payload(
                payload,
                state=store.load(),
                budget=budget,
                options=options,
                resumed=resumed,
                reused_stages=(*reused_stages, "publish"),
            )
    store.begin("publish", input_hash=publish_hash)
    try:
        published = publish_day(
            PublishOptions(
                repository_root=options.repository_root,
                game_date=options.game_date,
                run_id=analysis["run_id"],
                v1_root=options.v1_slate,
                fitted_path=(
                    options.repository_root / "data/fitted/v2-initial.json"
                ),
                config_path=options.repository_root / "config/model_v2.yaml",
                clock=options.clock,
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
    payload = {
        **analysis,
        "status": "complete",
        "input_hash": publish_hash,
        "published_root": str(published.root),
        "checksums": published.checksums,
    }
    output_hash = _write_result(publish_path, payload)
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
    prepare_ids = _player_ids(expected)
    prepare_queue = build_visual_work_queue(
        mode="prepare",
        manifest=base,
        player_game_ids=relationships,
        expected_player_ids=prepare_ids,
    )
    final_queue = ()
    required_ids = set(prepare_ids)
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
    current = _rebuild_manifest(
        base,
        {},
        player_game_ids=relationships,
    )
    if not target_ids:
        store.begin("source_delta", input_hash=stage_hash)
        state = store.complete(
            "source_delta",
            input_hash=stage_hash,
            output_hash=current["manifest_hash"],
        )
        _write_manifest(store, current)
        return current, None

    remaining = target_ids
    for attempt in range(options.budget.source_retry_limit + 1):
        if budget.remaining() <= 0:
            break
        store.begin("source_delta", input_hash=stage_hash)
        started = options.monotonic_clock()
        fetched = {}
        fetch_error = None
        try:
            response = options.visual_provider.fetch_many(
                remaining,
                timeout_seconds=budget.timeout(),
            )
            if not isinstance(response, Mapping):
                raise TypeError("Visual provider result must be a mapping")
            unexpected = set(response) - set(remaining)
            if unexpected:
                raise ValueError(
                    "Visual provider returned unrequested player IDs"
                )
            fetched = dict(response)
            merged = _rebuild_manifest(
                current,
                fetched,
                player_game_ids=relationships,
            )
            readiness = assess_visual_readiness(merged, remaining)
            current = merged
            remaining = tuple(
                sorted(
                    {
                        *readiness.weighted_only_ids,
                        *readiness.missing_ids,
                    }
                )
            )
        except Exception as error:
            fetch_error = error
        elapsed = max(
            0.0,
            float(options.monotonic_clock() - started),
        )
        if fetch_error is None and not remaining:
            state = store.complete(
                "source_delta",
                input_hash=stage_hash,
                output_hash=current["manifest_hash"],
                external_wait_seconds=elapsed,
            )
            _write_manifest(store, current)
            return current, None
        will_retry = (
            attempt < options.budget.source_retry_limit
            and budget.remaining() > 0
        )
        store.fail(
            "source_delta",
            input_hash=stage_hash,
            external_wait_seconds=elapsed,
            source_retry=will_retry,
        )
        if not will_retry:
            break

    return None, _blocked_source_result(
        options,
        store.load(),
        budget,
        target_ids=target_ids,
        missing_ids=remaining,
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


def _compile_inputs_with_manifest(inputs, manifest):
    required = _player_ids(inputs.slate)
    readiness = assess_visual_readiness(manifest, required)
    if not readiness.ready:
        missing = (*readiness.weighted_only_ids, *readiness.missing_ids)
        raise ValueError(
            f"raw Visual profile unavailable: {sorted(missing)[0]}"
        )
    return replace(
        inputs,
        visual_manifest=manifest,
        reliable_player_ids=readiness.raw_ready_ids,
    )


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
    return replace(
        options,
        repository_root=root,
        expected_lineups=Path(options.expected_lineups),
        confirmed_lineups=(
            Path(options.confirmed_lineups)
            if options.confirmed_lineups is not None
            else None
        ),
        v1_slate=(
            Path(options.v1_slate)
            if options.v1_slate is not None
            else None
        ),
    )


def _validate_budget(budget):
    if not isinstance(budget, TimeBudget):
        raise TypeError("budget must be TimeBudget")
    for field in ("normal_seconds", "targeted_seconds", "absolute_seconds"):
        value = float(getattr(budget, field))
        if not math.isfinite(value) or value <= 0:
            raise ValueError(f"budget {field} must be finite and positive")
    if (
        type(budget.source_retry_limit) is not int
        or budget.source_retry_limit != 1
    ):
        raise ValueError("source_retry_limit must be exactly 1")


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
    if root.is_file():
        return _file_hash(root)
    if not root.is_dir():
        raise ValueError("V1 path must be a file or directory")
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


def _pipeline_options(options, *, lineup_path, budget):
    return PipelineOptions(
        repository_root=options.repository_root,
        game_date=options.game_date,
        lineup_path=lineup_path,
        expected_lineup_path=options.expected_lineups,
        v1_root=options.v1_slate,
        fitted_path=options.repository_root / "data/fitted/v2-initial.json",
        config_path=options.repository_root / "config/model_v2.yaml",
        verify_full_recompute=True,
        max_cold_seconds=min(
            options.budget.normal_seconds,
            budget.remaining(),
        ),
        clock=options.clock,
        monotonic_clock=options.monotonic_clock,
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


def _pipeline_payload(run, *, input_hash, compiled_hash):
    return {
        "status": run.status,
        "input_hash": input_hash,
        "compiled_hash": compiled_hash,
        "run_id": run.run_id,
        "staging_root": str(run.staging_root),
        "metrics": deepcopy(run.metrics),
        "counts": deepcopy(run.counts),
        "parity": deepcopy(run.parity),
        "v2_counts": deepcopy(run.v2_counts),
        "generated_at": run.generated_at,
    }


def _write_result(path, payload):
    serialized = _json_value(payload)
    atomic_replace(Path(path), canonical_json_bytes(serialized))
    return canonical_json_hash(serialized)


def _write_manifest(store, manifest):
    atomic_replace(
        store.path.parent / "visual-manifest.json",
        canonical_json_bytes(manifest),
    )


def _read_matching_result(path, input_hash):
    payload = _read_optional_result(path)
    if payload is None or payload.get("input_hash") != input_hash:
        return None
    return payload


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
    return OperationResult("blocked", state, metrics)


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
