"""Cache-first orchestration for expected and confirmed KBO pregame slates."""

from __future__ import annotations

import copy
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timedelta, timezone
import hashlib
import inspect
import json
import math
from pathlib import Path
import re
import time
from typing import Any, Protocol

from analysis_tools.market_lines import fetch_or_load_market_lines
from analysis_tools.model_v2.comparison import compare_v1_v2
from analysis_tools.model_v2.config import load_config
from analysis_tools.model_v2.live_pipeline import project_live_slate
from analysis_tools.model_v2.market import (
    MarketThresholdError,
    build_threshold_snapshot,
    canonical_json_hash,
    normalize_thresholds,
    translate_thresholds,
)
from analysis_tools.model_v2.sources import (
    NaverHttpClient,
    NaverSourceAdapter,
    SourceSnapshotCache,
    TEAM_ALIASES,
)

from .bundle import (
    FrozenBundleInputs,
    build_frozen_bundle,
    normalize_starter_profile,
)
from .contracts import (
    CanonicalGame,
    CanonicalSlate,
    PipelineIssue,
    SourceRecord,
)
from .lineups import diff_lineups, normalize_lineup_document
from .market_authority import validate_market_authority
from .prepared_cache import (
    PreparedCache,
    atomic_replace,
    canonical_json_bytes,
    read_strict_json,
)
from .profile_contracts import is_complete_hitter_profile
from .response import (
    PlayerResponse,
    ResponseCache,
    aggregate_team_response,
    compute_player_response,
    response_key,
    starter_fingerprint,
)
from .source_index import discover_sources_with_issues
from .v1_adapter import load_v1_root, validate_v1_binding


KST = timezone(timedelta(hours=9))
PREPARE_STAGES = (
    "discover_sources",
    "normalize_expected_lineups",
    "build_player_index",
    "build_starter_index",
    "update_bullpen_ledger",
    "prepare_market",
    "prepare_expected_responses",
    "write_prepared_state",
)
FINALIZE_STAGES = (
    "normalize_final_lineups",
    "validate_identities",
    "calculate_delta",
    "targeted_refresh",
    "calculate_responses",
    "assemble_frozen_bundle",
    "project_v2",
    "verify_parity",
    "write_analysis_packet",
)
_TEAM_ALIAS_IDS = {
    " ".join(alias.casefold().split()): team_id
    for alias, team_id in TEAM_ALIASES.items()
}


@dataclass(frozen=True)
class PipelineOptions:
    repository_root: Path
    game_date: date
    lineup_path: Path | None
    expected_lineup_path: Path | None
    v1_root: Path | None
    fitted_path: Path
    config_path: Path
    verify_full_recompute: bool
    max_cold_seconds: float = 300.0
    targeted_refresher: TargetedRefresher | None = None
    clock: Any = lambda: datetime.now(KST)
    monotonic_clock: Any = time.perf_counter


@dataclass(frozen=True)
class RefreshResult:
    records: tuple[SourceRecord, ...]
    issues: tuple[PipelineIssue, ...]


@dataclass(frozen=True)
class RefreshRequest:
    source_kind: str
    game_ids: tuple[str, ...]
    player_ids: tuple[str, ...]


@dataclass(frozen=True)
class PipelineRun:
    status: str
    run_id: str
    game_date: date
    staging_root: Path
    games: dict[str, dict[str, Any]]
    counts: dict[str, int]
    metrics: dict[str, Any]
    parity: dict[str, Any]
    baseball_hashes: dict[str, str]
    threshold_hashes: dict[str, str]
    v2_counts: dict[str, int]
    hitter_count: int
    generated_at: str | None = None
    publication: dict[str, Any] | None = None


@dataclass(frozen=True)
class _ParitySnapshot:
    lineup_identity: dict[str, Any]
    source_hashes: dict[str, str]
    response: dict[str, Any]
    v2_input_hashes: dict[str, str]
    v2_projection_hashes: dict[str, str]


class TargetedRefresher(Protocol):
    def refresh(
        self,
        *,
        source_kind: str,
        game_ids: tuple[str, ...],
        player_ids: tuple[str, ...],
        timeout_seconds: float | None = None,
    ) -> RefreshResult:
        ...


class DefaultTargetedRefresher:
    """Refresh network-safe sources and surface browser-backed misses."""

    def __init__(
        self,
        repository_root: Path,
        game_date: date,
        *,
        naver_adapter=None,
    ) -> None:
        self.repository_root = Path(repository_root)
        self.game_date = game_date
        self.naver_adapter = naver_adapter or NaverSourceAdapter(
            SourceSnapshotCache(
                self.repository_root / "cache" / "model-v2-sources"
            ),
            NaverHttpClient(),
        )

    def refresh(
        self,
        *,
        source_kind: str,
        game_ids: tuple[str, ...],
        player_ids: tuple[str, ...],
        timeout_seconds: float | None = None,
    ) -> RefreshResult:
        normalized = source_kind.casefold().replace("-", "_")
        if normalized == "naver":
            cache_arguments = {}
            cache_date_result = self.naver_adapter.cache_date_result
            if (
                timeout_seconds is not None
                and _accepts_keyword(
                    cache_date_result, "timeout_seconds"
                )
            ):
                cache_arguments["timeout_seconds"] = timeout_seconds
            result = cache_date_result(
                self.game_date, **cache_arguments
            )
            cache = getattr(self.naver_adapter, "cache", None)
            if isinstance(cache, SourceSnapshotCache):
                records = _cached_naver_records(
                    cache, self.game_date, game_ids
                )
            else:
                records = tuple(
                    _source_record_from_cached_snapshot(row)
                    for row in getattr(result, "snapshots", ())
                )
            return RefreshResult(tuple(records), ())
        if normalized == "market":
            market_arguments = {
                "game_date": self.game_date.isoformat(),
                "cache_root": (
                    self.repository_root
                    / "cache"
                    / "market-lines"
                ),
                "refresh": True,
            }
            if timeout_seconds is not None:
                market_arguments["timeout_seconds"] = timeout_seconds
            payload, path, _cache_hit = fetch_or_load_market_lines(
                **market_arguments
            )
            observed_at = _payload_timestamp(payload)
            return RefreshResult(
                (
                    SourceRecord(
                        source_kind="market",
                        path=Path(path),
                        observed_at=observed_at,
                        statistics_through=None,
                        content_hash=_hash_file(Path(path)),
                        freshness_status="fresh",
                    ),
                ),
                (),
            )
        if normalized in {
            "statiz",
            "statiz_batters",
            "visual",
            "visual_batter",
            "visual_baseball",
        }:
            return RefreshResult(
                records=(),
                issues=tuple(
                    PipelineIssue(
                        stage=f"{source_kind}_delta",
                        game_id=game_id,
                        player_id=player_id,
                        reason="player_cache_miss",
                        retry="operator_source_session",
                        quality_impact=f"partial_{source_kind}_player",
                    )
                    for game_id in game_ids
                    for player_id in player_ids or (None,)
                ),
            )
        raise ValueError(f"unsupported targeted source: {source_kind}")


def _accepts_keyword(callable_object, keyword):
    try:
        parameters = inspect.signature(callable_object).parameters
    except (TypeError, ValueError):
        return False
    return (
        keyword in parameters
        or any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in parameters.values()
        )
    )


@contextmanager
def measured_stage(metrics, name, clock=time.perf_counter):
    started_at = datetime.now(KST).isoformat(timespec="milliseconds")
    started = clock()
    row = {"name": name, "started_at": started_at, "status": "running"}
    metrics.setdefault("stages", []).append(row)
    try:
        yield row
    except Exception:
        row["status"] = "failed"
        raise
    else:
        row["status"] = "completed"
    finally:
        row["elapsed_seconds"] = round(clock() - started, 6)
        row["ended_at"] = datetime.now(KST).isoformat(timespec="milliseconds")


def refresh_with_budget(
    refresher, request, *, deadline, clock=time.perf_counter
):
    last = RefreshResult((), ())
    for _attempt in (1, 2):
        before = clock()
        if before >= deadline:
            return RefreshResult(
                (),
                (
                    *last.issues,
                    _deadline_issue(request.source_kind),
                ),
            )
        refresh_arguments = {
            "source_kind": request.source_kind,
            "game_ids": request.game_ids,
            "player_ids": request.player_ids,
        }
        try:
            parameters = inspect.signature(
                refresher.refresh
            ).parameters
        except (TypeError, ValueError):
            parameters = {}
        if (
            "timeout_seconds" in parameters
            or any(
                parameter.kind is inspect.Parameter.VAR_KEYWORD
                for parameter in parameters.values()
            )
        ):
            refresh_arguments["timeout_seconds"] = deadline - before
        last = refresher.refresh(
            **refresh_arguments
        )
        if clock() >= deadline:
            return RefreshResult(
                (),
                (
                    *last.issues,
                    _deadline_issue(request.source_kind),
                ),
            )
        if last.records or not last.issues:
            return last
    return RefreshResult(
        last.records,
        tuple(replace(issue, retry="none") for issue in last.issues),
    )


def _deadline_issue(source_kind, *, game_id=None):
    return PipelineIssue(
        stage=f"{source_kind}_delta",
        game_id=game_id,
        reason="cold_path_deadline_exceeded",
        retry="none",
        quality_impact=f"partial_{source_kind}",
    )


def reprice_cached_v2_game(
    cached_artifact, thresholds, *, priority_policy, priority_context
):
    artifact = copy.deepcopy(cached_artifact)
    threshold_snapshot = normalize_thresholds(thresholds)
    artifact["market_evaluation"] = translate_thresholds(
        artifact["baseball_projection"],
        threshold_snapshot,
        priority_policy=priority_policy,
        priority_context=priority_context,
    )
    artifact["market_evaluation"]["provenance"] = dict(
        threshold_snapshot.provenance
    )
    artifact["market_evaluation"]["threshold_snapshot"] = thresholds
    artifact["market_status"] = artifact["market_evaluation"]["status"]
    artifact["provenance"]["threshold_hash"] = canonical_json_hash(thresholds)
    artifact["artifact_hash"] = canonical_json_hash(
        {key: value for key, value in artifact.items() if key != "artifact_hash"}
    )
    return artifact


def compare_incremental_full(incremental, full):
    if incremental.lineup_identity != full.lineup_identity:
        raise ValueError("parity mismatch: lineup identity")
    if incremental.source_hashes != full.source_hashes:
        raise ValueError("parity mismatch: source hashes")
    for game_id in incremental.response:
        for side in ("away", "home"):
            for scope in ("all", "top_six"):
                for metric in ("pitch_avg", "velocity_avg"):
                    left = incremental.response[game_id][side][scope][metric]
                    right = full.response[game_id][side][scope][metric]
                    if abs(left - right) > 1e-9:
                        raise ValueError(
                            f"parity mismatch: {game_id} {side} "
                            f"{scope} {metric}"
                        )
    if incremental.v2_input_hashes != full.v2_input_hashes:
        raise ValueError("parity mismatch: V2 input hashes")
    if incremental.v2_projection_hashes != full.v2_projection_hashes:
        raise ValueError("parity mismatch: V2 projection hashes")


def prepare_day(options: PipelineOptions) -> PipelineRun:
    """Build durable source, identity, and response indexes for one date."""

    root = _validate_options(options, require_lineup=False)
    if options.expected_lineup_path is None:
        raise ValueError("expected lineup path is required")
    expected_preview = _read_input_json(options.expected_lineup_path)
    expected_preview_slate = normalize_lineup_document(
        expected_preview,
        game_date=options.game_date,
        phase="EXPECTED",
    )
    first_pitch_cutoff = min(
        (
            game.scheduled_first_pitch
            for game in expected_preview_slate.games
        ),
        default=None,
    )
    metrics = _metrics_root()
    issues: list[PipelineIssue] = []
    cache = PreparedCache(root / "cache" / "pregame")
    payloads: dict[str, dict[str, Any]] = {}

    with measured_stage(metrics, PREPARE_STAGES[0]):
        discovered = discover_sources_with_issues(
            root,
            options.game_date,
            first_pitch_cutoff=first_pitch_cutoff,
        )
        issues.extend(discovered.issues)
        source_documents = _load_source_documents(
            discovered.records, options.game_date
        )
        payloads["source-index"] = {
            "schema_version": "pregame-source-index.v1",
            "records": [_source_record_dict(row) for row in discovered.records],
            "contexts": _collect_mapping(source_documents, "contexts"),
            "batting_cycles": _collect_mapping(
                source_documents, "batting_cycles", "cycles"
            ),
        }

    with measured_stage(metrics, PREPARE_STAGES[1]):
        expected_document = _read_input_json(options.expected_lineup_path)
        if (
            expected_document.get("phase") is not None
            and str(expected_document["phase"]).upper() != "EXPECTED"
        ):
            raise ValueError("expected lineup phase must be EXPECTED")
        expected_slate = normalize_lineup_document(
            expected_document,
            game_date=options.game_date,
            phase="EXPECTED",
        )
        _validate_slate_causality(expected_slate, label="expected slate")
        payloads["expected-lineups"] = {
            "schema_version": "pregame-lineups.v1",
            "document": expected_document,
        }

    with measured_stage(metrics, PREPARE_STAGES[2]):
        (
            players,
            identities,
            visual,
            visual_hashes,
            precomputed_responses,
            precomputed_exclusions,
            approved_exclusions,
        ) = _prepare_player_index(expected_slate, source_documents)
        payloads["player-index"] = {
            "schema_version": "pregame-player-index.v1",
            "players": players,
            "identities": identities,
            "visual_batters": visual,
            "visual_source_hashes": visual_hashes,
            "precomputed_responses": precomputed_responses,
            "precomputed_response_exclusions": precomputed_exclusions,
            "approved_response_exclusions": approved_exclusions,
        }

    with measured_stage(metrics, PREPARE_STAGES[3]):
        starter_profiles = _collect_starter_profiles(source_documents)
        payloads["starter-index"] = {
            "schema_version": "pregame-starter-index.v1",
            "games": {
                game.game_id: {
                    "away_starter": asdict(game.away_starter),
                    "home_starter": asdict(game.home_starter),
                }
                for game in expected_slate.games
            },
            "profiles": starter_profiles,
        }

    with measured_stage(metrics, PREPARE_STAGES[4]):
        payloads["bullpen-index"] = {
            "schema_version": "pregame-bullpen-index.v1",
            "teams": _collect_mapping(
                source_documents, "bullpen_profiles", "bullpens"
            ),
        }

    with measured_stage(metrics, PREPARE_STAGES[5]):
        payloads["market"] = {
            "schema_version": "pregame-market.v1",
            "games": _collect_market_games(
                source_documents, expected_slate
            ),
            "authority": _collect_market_authority(
                source_documents, expected_slate
            ),
        }

    with measured_stage(metrics, PREPARE_STAGES[6]):
        (
            responses,
            aggregates,
            response_issues,
            recomputes,
            response_cache_metrics,
        ) = _calculate_responses(
            expected_slate,
            payloads["player-index"],
            payloads["starter-index"],
            cache.root,
            use_cache=True,
        )
        issues.extend(response_issues)
        metrics["visual_player_recomputes"] = recomputes
        metrics["cache"].update(
            {
                "response_reads": response_cache_metrics["reads"],
                "response_hits": response_cache_metrics["hits"],
                "response_misses": response_cache_metrics["misses"],
            }
        )
        payloads["expected-response"] = {
            "schema_version": "pregame-response-index.v1",
            "players": {
                key: asdict(value) for key, value in responses.items()
            },
            "games": aggregates,
        }

    with measured_stage(metrics, PREPARE_STAGES[7]):
        payloads["timing"] = {
            "schema_version": "pregame-timing.v1",
            "prepared_at": _clock_timestamp(options.clock),
            "metrics": metrics,
        }
        hashes = {
            name: cache.write(options.game_date, name, payload).content_hash
            for name, payload in payloads.items()
        }

    metrics["limitations"] = [issue.to_dict() for issue in issues]
    run_id = canonical_json_hash(
        {"game_date": options.game_date.isoformat(), "prepared": hashes}
    ).removeprefix("sha256:")[:20]
    staging_root = (
        root / "cache" / "pregame" / options.game_date.isoformat()
        / "staging" / f"prepare-{run_id}"
    )
    staging_root.mkdir(parents=True, exist_ok=True)
    games = {
        game.game_id: {
            "status": "partial" if _issues_for_game(issues, game.game_id) else "completed",
            "issues": [
                issue.to_dict()
                for issue in _issues_for_game(issues, game.game_id)
            ],
        }
        for game in expected_slate.games
    }
    counts = _game_counts(games)
    run = PipelineRun(
        "partial" if counts["partial"] else "prepared",
        run_id,
        options.game_date,
        staging_root,
        games,
        counts,
        metrics,
        {"status": "not_run"},
        {},
        {},
        {},
        sum(len(side.players) for game in expected_slate.games for side in (game.away, game.home)),
        payloads["timing"]["prepared_at"],
    )
    _write_pipeline_run(run)
    return run


def finalize_day(options: PipelineOptions) -> PipelineRun:
    """Finalize one confirmed slate with game-isolated errors and parity."""

    root = _validate_options(options, require_lineup=True)
    deadline = options.monotonic_clock() + options.max_cold_seconds
    metrics = _metrics_root()
    cache = PreparedCache(root / "cache" / "pregame")
    prepared = _read_prepared(cache, options.game_date)
    starter_fallbacks = prepared["starter-index"].get("games", {})
    all_issues: list[PipelineIssue] = []

    with measured_stage(metrics, FINALIZE_STAGES[0]):
        expected_document = prepared["expected-lineups"]["document"]
        expected_slate = normalize_lineup_document(
            expected_document,
            game_date=options.game_date,
            phase="EXPECTED",
            starter_fallbacks=starter_fallbacks,
        )
        _validate_slate_causality(expected_slate, label="expected slate")
        final_document = _read_input_json(options.lineup_path)
        (
            final_slate,
            normalization_issues,
            raw_game_ids,
            starter_events,
        ) = _normalize_final_games(
            final_document,
            game_date=options.game_date,
            starter_fallbacks=starter_fallbacks,
            expected_games={
                game.game_id: game for game in expected_slate.games
            },
        )
        all_issues.extend(normalization_issues)
        _validate_slate_causality(final_slate, label="final slate")
        _validate_prepared_source_causality(
            prepared["source-index"], final_slate
        )

    game_rows = {
        game_id: {
            "status": "blocked"
            if _issues_for_game(normalization_issues, game_id)
            else "completed",
            "issues": [
                issue.to_dict()
                for issue in _issues_for_game(normalization_issues, game_id)
            ],
        }
        for game_id in raw_game_ids
    }
    with measured_stage(metrics, FINALIZE_STAGES[1]):
        identity_issues = _validate_identities(
            expected_slate,
            final_slate,
            prepared["player-index"],
            prepared["starter-index"],
        )
        all_issues.extend(identity_issues)
        _apply_issues(game_rows, identity_issues, blocking=True)

    with measured_stage(metrics, FINALIZE_STAGES[2]):
        slate_delta = diff_lineups(expected_slate, final_slate)
        for game_id in starter_events:
            delta = slate_delta.games.get(game_id)
            if delta is not None:
                slate_delta.games[game_id] = replace(
                    delta,
                    starter_changed=True,
                    recompute_both_team_responses=True,
                )
        metrics["lineup_deltas"] = {
            game_id: asdict(delta)
            for game_id, delta in slate_delta.games.items()
        }

    refresh_deadline_stage = None
    with measured_stage(metrics, FINALIZE_STAGES[3]):
        refresh_requests = _refresh_requests(
            final_slate,
            prepared["player-index"],
            prepared["starter-index"],
            prepared["market"],
        )
        refresher = options.targeted_refresher or DefaultTargetedRefresher(
            root, options.game_date
        )
        for request in refresh_requests:
            try:
                refreshed = refresh_with_budget(
                    refresher,
                    request,
                    deadline=deadline,
                    clock=options.monotonic_clock,
                )
            except Exception as error:
                refreshed = _failed_refresh(request, error)
            refresh_deadline_crossed = (
                any(
                    issue.reason == "cold_path_deadline_exceeded"
                    for issue in refreshed.issues
                )
                or options.monotonic_clock() >= deadline
            )
            refresh_issues = [
                *_scope_refresh_issues(request, refreshed.issues)
            ]
            if refresh_deadline_crossed:
                if not any(
                    issue.reason == "cold_path_deadline_exceeded"
                    for issue in refresh_issues
                ):
                    refresh_issues.extend(
                        _scope_refresh_issues(
                            request,
                            (_deadline_issue(request.source_kind),),
                        )
                    )
            else:
                refresh_issues.extend(
                    _consume_refresh_records(
                        cache,
                        options.game_date,
                        prepared,
                        request,
                        refreshed.records,
                        final_slate,
                    )
                )
                unresolved = _refresh_issues_for_request(
                    request, final_slate, prepared
                )
                refresh_issues.extend(
                    issue
                    for issue in unresolved
                    if issue not in refresh_issues
                )
            all_issues.extend(refresh_issues)
            _apply_issues(game_rows, refresh_issues, blocking=False)
            metrics["targeted_refreshes"].append(
                {
                    "source_kind": request.source_kind,
                    "game_ids": list(request.game_ids),
                    "player_ids": list(request.player_ids),
                    "record_count": len(refreshed.records),
                    "issues": [issue.to_dict() for issue in refresh_issues],
                }
            )
            if refresh_deadline_crossed:
                refresh_deadline_stage = request.source_kind
                break

    if refresh_deadline_stage is not None:
        return _deadline_partial_run(
            root=root,
            options=options,
            metrics=metrics,
            game_rows=game_rows,
            all_issues=all_issues,
            slate=_slate_without_blocked(final_slate, game_rows),
            stage=refresh_deadline_stage,
        )

    eligible_slate = _slate_without_blocked(final_slate, game_rows)
    with measured_stage(metrics, FINALIZE_STAGES[4]):
        (
            responses,
            aggregates,
            response_issues,
            recomputes,
            response_cache_metrics,
        ) = _calculate_responses(
            eligible_slate,
            prepared["player-index"],
            prepared["starter-index"],
            cache.root,
            use_cache=True,
        )
        metrics["visual_player_recomputes"] = recomputes
        metrics["cache"].update(
            {
                "response_reads": response_cache_metrics["reads"],
                "response_hits": response_cache_metrics["hits"],
                "response_misses": response_cache_metrics["misses"],
            }
        )
        all_issues.extend(response_issues)
        _apply_issues(game_rows, response_issues, blocking=False)
        eligible_slate = _slate_without_blocked(final_slate, game_rows)

    bundle_issues = _bundle_input_issues(eligible_slate, prepared)
    all_issues.extend(bundle_issues)
    _apply_issues(game_rows, bundle_issues, blocking=True)
    eligible_slate = _slate_without_blocked(final_slate, game_rows)
    eligible_game_ids = {game.game_id for game in eligible_slate.games}
    responses = {
        key: value
        for key, value in responses.items()
        if key.split(":", 1)[0] in eligible_game_ids
    }
    aggregates = {
        game_id: value
        for game_id, value in aggregates.items()
        if game_id in eligible_game_ids
    }
    bundle_inputs = _bundle_inputs(
        eligible_slate,
        prepared,
        responses,
        options.fitted_path,
        final_source_path=options.lineup_path,
    )
    baseball_keys = _baseball_keys(
        eligible_slate, bundle_inputs, options.fitted_path, options.config_path
    )
    threshold_hashes = {
        game.game_id: canonical_json_hash(
            bundle_inputs.thresholds[game.game_id]
        )
        for game in eligible_slate.games
    }
    if (
        eligible_slate.games
        and options.monotonic_clock() >= deadline
    ):
        return _deadline_partial_run(
            root=root,
            options=options,
            metrics=metrics,
            game_rows=game_rows,
            all_issues=all_issues,
            slate=eligible_slate,
            stage="assemble_frozen_bundle",
            threshold_hashes=threshold_hashes,
            v2_counts={
                "projected": 0,
                "blocked": len(eligible_slate.games),
                "market_partial": 0,
            },
        )
    freeze_at = options.clock()
    _validate_generation_time(
        eligible_slate, freeze_at, label="freeze time"
    )
    run_id = canonical_json_hash(
        {
            "date": options.game_date.isoformat(),
            "lineup": _lineup_identity(eligible_slate),
            "baseball": baseball_keys,
            "thresholds": threshold_hashes,
            "freeze_at": freeze_at.isoformat(),
        }
    ).removeprefix("sha256:")[:20]
    staging_root = (
        root / "cache" / "pregame" / options.game_date.isoformat()
        / "staging" / run_id
    )
    staging_root.mkdir(parents=True, exist_ok=True)

    with measured_stage(metrics, FINALIZE_STAGES[5]):
        bundle = build_frozen_bundle(
            bundle_inputs,
            staging_root / "v2-input",
            clock=lambda: freeze_at,
        )
        source_hashes = _bundle_source_hashes(bundle.root)

    if (
        eligible_slate.games
        and options.monotonic_clock() >= deadline
    ):
        return _deadline_partial_run(
            root=root,
            options=options,
            metrics=metrics,
            game_rows=game_rows,
            all_issues=all_issues,
            slate=eligible_slate,
            stage="assemble_frozen_bundle",
            run_id=run_id,
            staging_root=staging_root,
            threshold_hashes=threshold_hashes,
            v2_counts={
                "projected": 0,
                "blocked": len(eligible_slate.games),
                "market_partial": 0,
            },
            generated_at=freeze_at.isoformat(),
        )

    with measured_stage(metrics, FINALIZE_STAGES[6]):
        v2_started = time.perf_counter()
        v2_result, artifacts, used_cache = _project_or_reprice(
            options,
            bundle,
            eligible_slate,
            baseball_keys,
            bundle_inputs.thresholds,
            staging_root,
            metrics,
            bundle_inputs,
            freeze_at,
        )
        metrics["v2_seconds"] = round(time.perf_counter() - v2_started, 6)
        _merge_v2_statuses(game_rows, v2_result)
        v2_input_hashes = {
            game_id: str(artifact["baseball_input_hash"])
            for game_id, artifact in artifacts.items()
        }
        baseball_hashes = {
            game_id: str(artifact["baseball_hash"])
            for game_id, artifact in artifacts.items()
        }

    v2_counts = {
        "projected": int(v2_result.get("projected", 0)),
        "blocked": int(v2_result.get("blocked", 0)),
        "market_partial": int(v2_result.get("market_partial", 0)),
    }
    if (
        eligible_slate.games
        and options.monotonic_clock() >= deadline
    ):
        return _deadline_partial_run(
            root=root,
            options=options,
            metrics=metrics,
            game_rows=game_rows,
            all_issues=all_issues,
            slate=eligible_slate,
            stage="project_v2",
            run_id=run_id,
            staging_root=staging_root,
            threshold_hashes=threshold_hashes,
            baseball_hashes=baseball_hashes,
            v2_counts=v2_counts,
            generated_at=freeze_at.isoformat(),
        )

    bullpen_issues = _bullpen_date_issues(
        eligible_slate, bundle_inputs.bullpen_profiles
    )
    all_issues.extend(bullpen_issues)
    _apply_issues(game_rows, bullpen_issues, blocking=False)

    incremental = _ParitySnapshot(
        _lineup_identity(eligible_slate),
        source_hashes,
        aggregates,
        v2_input_hashes,
        baseball_hashes,
    )
    parity_state = _load_parity_state(root)
    effective_verify = _effective_parity_verify(
        options.verify_full_recompute,
        parity_state["passed_final_dates"],
    )
    parity: dict[str, Any]
    parity_failed = False
    with measured_stage(metrics, FINALIZE_STAGES[7]):
        parity_started = time.perf_counter()
        if effective_verify and eligible_slate.games:
            try:
                (
                    full_responses,
                    full_aggregates,
                    full_issues,
                    full_recomputes,
                    _full_cache_metrics,
                ) = (
                    _calculate_responses(
                        eligible_slate,
                        prepared["player-index"],
                        prepared["starter-index"],
                        cache.root,
                        use_cache=False,
                    )
                )
                metrics["parity_response_recomputes"] = full_recomputes
                if full_issues:
                    raise ValueError("full recompute contains response issues")
                full_inputs = _bundle_inputs(
                    eligible_slate,
                    prepared,
                    full_responses,
                    options.fitted_path,
                    final_source_path=options.lineup_path,
                )
                full_bundle = build_frozen_bundle(
                    full_inputs,
                    staging_root / "parity-full" / "v2-input",
                    clock=lambda: freeze_at,
                )
                full_v2 = project_live_slate(
                    manifest_path=full_bundle.manifest_path,
                    fitted_path=options.fitted_path,
                    config_path=options.config_path,
                    repository_root=full_bundle.root,
                    mode="prospective",
                    output_root=staging_root / "parity-full" / "v2-output",
                    report_root=staging_root / "parity-full" / "v2-reports",
                    v1_root=options.v1_root,
                    shadow_start_path=None,
                )
                full_artifacts = _load_projected_artifacts(full_v2)
                full_snapshot = _ParitySnapshot(
                    _lineup_identity(eligible_slate),
                    _bundle_source_hashes(full_bundle.root),
                    full_aggregates,
                    {
                        game_id: str(row["baseball_input_hash"])
                        for game_id, row in full_artifacts.items()
                    },
                    {
                        game_id: str(row["baseball_hash"])
                        for game_id, row in full_artifacts.items()
                    },
                )
                compare_incremental_full(incremental, full_snapshot)
                parity = {
                    "status": "passed",
                    "forced": not options.verify_full_recompute,
                    "used_cached_incremental": used_cache,
                    "tolerance": 1e-9,
                }
                if all(
                    row["status"] == "completed"
                    for row in game_rows.values()
                ) and len(artifacts) == len(raw_game_ids):
                    _record_parity_result(
                        root,
                        parity_state,
                        options.game_date,
                        passed=True,
                    )
                else:
                    _record_parity_result(
                        root,
                        parity_state,
                        options.game_date,
                        passed=False,
                    )
            except ValueError as error:
                parity_failed = True
                _record_parity_result(
                    root,
                    parity_state,
                    options.game_date,
                    passed=False,
                )
                parity = {
                    "status": "failed",
                    "forced": not options.verify_full_recompute,
                    "reason": str(error) or type(error).__name__,
                    "tolerance": 1e-9,
                }
        else:
            parity = {
                "status": "not_required",
                "forced": False,
                "reason": "five_distinct_final_dates_passed"
                if eligible_slate.games
                else "no_eligible_games",
            }
        metrics["parity_seconds"] = round(
            time.perf_counter() - parity_started, 6
        )
        metrics["parity"] = parity

    if (
        eligible_slate.games
        and options.monotonic_clock() >= deadline
    ):
        _record_parity_result(
            root,
            parity_state,
            options.game_date,
            passed=False,
        )
        parity = {
            **parity,
            "status": "incomplete",
            "reason": "cold_path_deadline_exceeded",
        }
        metrics["parity"] = parity
        return _deadline_partial_run(
            root=root,
            options=options,
            metrics=metrics,
            game_rows=game_rows,
            all_issues=all_issues,
            slate=eligible_slate,
            stage="verify_parity",
            run_id=run_id,
            staging_root=staging_root,
            parity=parity,
            threshold_hashes=threshold_hashes,
            baseball_hashes=baseball_hashes,
            v2_counts=v2_counts,
            generated_at=freeze_at.isoformat(),
        )

    with measured_stage(metrics, FINALIZE_STAGES[8]):
        metrics["limitations"] = [issue.to_dict() for issue in all_issues]
        packet = _analysis_packet(
            options.game_date,
            bundle.frozen_input_hash,
            eligible_slate,
            bundle_inputs,
            responses,
            aggregates,
            artifacts,
            all_issues,
            parity,
        )
        atomic_replace(
            staging_root / "analysis-packet.json",
            canonical_json_bytes(packet),
        )
        atomic_replace(
            staging_root / "analysis-packet.md",
            _analysis_packet_markdown(packet).encode("utf-8"),
        )

    counts = _game_counts(game_rows)
    if parity_failed:
        status = "parity_failure"
    elif counts["completed"] == 0 and counts["partial"] == 0:
        status = "blocked"
    elif counts["blocked"] or counts["partial"]:
        status = "partial"
    else:
        v1_started = time.perf_counter()
        status = _v1_status(
            options.v1_root,
            tuple(
                game
                for game in eligible_slate.games
                if game.game_id in artifacts
            ),
            bundle.frozen_input_hash,
        )
        metrics["v1_seconds"] = round(time.perf_counter() - v1_started, 6)
    if eligible_slate.games and options.monotonic_clock() >= deadline:
        _record_parity_result(
            root,
            parity_state,
            options.game_date,
            passed=False,
        )
        parity = {
            **parity,
            "status": "incomplete",
            "reason": "cold_path_deadline_exceeded",
        }
        metrics["parity"] = parity
        return _deadline_partial_run(
            root=root,
            options=options,
            metrics=metrics,
            game_rows=game_rows,
            all_issues=all_issues,
            slate=eligible_slate,
            stage="finalize",
            run_id=run_id,
            staging_root=staging_root,
            parity=parity,
            threshold_hashes=threshold_hashes,
            baseball_hashes=baseball_hashes,
            v2_counts=v2_counts,
            generated_at=freeze_at.isoformat(),
        )
    run = PipelineRun(
        status,
        run_id,
        options.game_date,
        staging_root,
        game_rows,
        counts,
        metrics,
        parity,
        baseball_hashes,
        threshold_hashes,
        v2_counts,
        sum(
            len(side.players)
            for game in eligible_slate.games
            for side in (game.away, game.home)
        ),
        freeze_at.isoformat(),
    )
    _write_pipeline_run(run)
    return run


def _deadline_partial_run(
    *,
    root,
    options,
    metrics,
    game_rows,
    all_issues,
    slate,
    stage,
    run_id=None,
    staging_root=None,
    parity=None,
    threshold_hashes=None,
    baseball_hashes=None,
    v2_counts=None,
    generated_at=None,
):
    deadline_issues = []
    for game in slate.games:
        if any(
            issue.reason == "cold_path_deadline_exceeded"
            and issue.game_id == game.game_id
            for issue in all_issues
        ):
            continue
        deadline_issues.append(
            _deadline_issue(stage, game_id=game.game_id)
        )
    all_issues.extend(deadline_issues)
    _apply_issues(game_rows, deadline_issues, blocking=False)
    metrics["limitations"] = [
        issue.to_dict() for issue in all_issues
    ]
    if run_id is None:
        run_id = canonical_json_hash(
            {
                "date": options.game_date.isoformat(),
                "lineup": _lineup_identity(slate),
                "status": "cold_path_deadline_exceeded",
                "stage": stage,
            }
        ).removeprefix("sha256:")[:20]
    if staging_root is None:
        staging_root = (
            root
            / "cache"
            / "pregame"
            / options.game_date.isoformat()
            / "staging"
            / run_id
        )
    staging_root.mkdir(parents=True, exist_ok=True)
    parity = parity or {"status": "not_run"}
    packet_path = staging_root / "analysis-packet.json"
    if packet_path.exists():
        packet = read_strict_json(
            packet_path, label="analysis packet"
        )
        packet["data_limitations"] = metrics["limitations"]
        packet["parity"] = parity
        atomic_replace(
            packet_path,
            canonical_json_bytes(packet),
        )
        atomic_replace(
            staging_root / "analysis-packet.md",
            _analysis_packet_markdown(packet).encode("utf-8"),
        )
    run = PipelineRun(
        status="partial",
        run_id=run_id,
        game_date=options.game_date,
        staging_root=staging_root,
        games=game_rows,
        counts=_game_counts(game_rows),
        metrics=metrics,
        parity=parity,
        baseball_hashes=baseball_hashes or {},
        threshold_hashes=threshold_hashes or {},
        v2_counts=v2_counts
        or {
            "projected": 0,
            "blocked": len(slate.games),
            "market_partial": 0,
        },
        hitter_count=sum(
            len(side.players)
            for game in slate.games
            for side in (game.away, game.home)
        ),
        generated_at=generated_at or _clock_timestamp(options.clock),
    )
    _write_pipeline_run(run)
    return run


def _metrics_root():
    return {
        "stages": [],
        "cache": {},
        "targeted_refreshes": [],
        "lineup_deltas": {},
        "v1_seconds": 0.0,
        "v2_seconds": 0.0,
        "parity": {},
        "limitations": [],
        "visual_player_recomputes": 0,
        "parity_response_recomputes": 0,
        "v2_baseball_recomputes": 0,
        "v2_market_retranslations": 0,
    }


def _validate_options(options, *, require_lineup):
    if not isinstance(options, PipelineOptions):
        raise TypeError("options must be PipelineOptions")
    lexical_root = Path(options.repository_root).absolute()
    if lexical_root.is_symlink():
        raise ValueError("repository root must be a real directory")
    root = lexical_root.resolve(strict=True)
    if not root.is_dir():
        raise ValueError("repository root must be a real directory")
    if type(options.game_date) is not date:
        raise ValueError("game_date must be a date")
    if not callable(options.clock) or not callable(
        options.monotonic_clock
    ):
        raise ValueError("pipeline clocks must be callable")
    if (
        isinstance(options.max_cold_seconds, bool)
        or not isinstance(options.max_cold_seconds, (int, float))
        or not math.isfinite(float(options.max_cold_seconds))
        or not 0 < float(options.max_cold_seconds) <= 300.0
    ):
        raise ValueError(
            "max_cold_seconds must be greater than zero and at most 300.0"
        )
    for label, path in (
        ("fitted artifact", options.fitted_path),
        ("configuration", options.config_path),
    ):
        lexical = Path(path).absolute()
        if lexical.is_symlink():
            raise ValueError(f"{label} must be a real file")
        resolved = lexical.resolve(strict=True)
        if not resolved.is_file():
            raise ValueError(f"{label} must be a real file")
    if require_lineup and options.lineup_path is None:
        raise ValueError("final lineup path is required")
    for label, path in (
        ("final lineup", options.lineup_path),
        ("expected lineup", options.expected_lineup_path),
    ):
        if path is None:
            continue
        lexical = Path(path).absolute()
        if lexical.is_symlink():
            raise ValueError(f"{label} must be a real file")
        resolved = lexical.resolve(strict=True)
        if not resolved.is_file():
            raise ValueError(f"{label} must be a real file")
    return root


def _clock_timestamp(clock):
    value = clock()
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("pipeline clock must return an aware datetime")
    return value.isoformat()


def _validate_generation_time(slate, value, *, label):
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError(f"{label} must be timezone-aware")
    if any(value >= game.scheduled_first_pitch for game in slate.games):
        raise ValueError(f"{label} must be strictly before first pitch")


def _read_input_json(path):
    if path is None:
        raise ValueError("input path is required")
    return read_strict_json(Path(path), label="pipeline input")


def _read_prepared(cache, game_date):
    names = (
        "source-index",
        "player-index",
        "starter-index",
        "bullpen-index",
        "market",
        "expected-lineups",
        "expected-response",
        "timing",
    )
    try:
        return {name: cache.read(game_date, name).payload for name in names}
    except FileNotFoundError as error:
        raise ValueError(
            "prepared state is unavailable; run prepare_day first"
        ) from error


def _normalize_final_games(
    document,
    *,
    game_date,
    starter_fallbacks,
    expected_games,
):
    if str(document.get("game_date")) != game_date.isoformat():
        raise ValueError("lineup game_date does not match requested date")
    if (
        document.get("phase") is not None
        and str(document["phase"]).upper() != "FINAL"
    ):
        raise ValueError("final lineup phase must be FINAL")
    captured_value = document.get("captured_at", document.get("generated_at"))
    captured_at = datetime.fromisoformat(str(captured_value))
    if captured_at.utcoffset() is None:
        raise ValueError("captured_at must be timezone-aware")
    raw_games = document.get("games")
    if not isinstance(raw_games, list):
        raise ValueError("final lineup games must be a list")
    _validate_raw_final_causality(raw_games, captured_at, game_date)
    games = []
    issues = []
    raw_game_ids = []
    starter_events = set()
    seen = set()
    for ordinal, raw in enumerate(raw_games, 1):
        game_id = (
            str(raw.get("game_id"))
            if isinstance(raw, dict) and raw.get("game_id")
            else f"BLOCKED-GAME-{ordinal:04d}"
        )
        if game_id in seen:
            raise ValueError("game IDs must be unique")
        seen.add(game_id)
        raw_game_ids.append(game_id)
        if isinstance(raw, dict) and (
            not raw.get("away_starter") or not raw.get("home_starter")
        ):
            starter_events.add(game_id)
        normalized_raw = raw
        if isinstance(raw, dict):
            normalized_raw = dict(raw)
            for starter_key in ("away_starter", "home_starter"):
                if not normalized_raw.get(starter_key):
                    normalized_raw.pop(starter_key, None)
            expected = expected_games.get(game_id)
            if (
                expected is not None
                and not normalized_raw.get("scheduled_first_pitch")
                and not normalized_raw.get("first_pitch")
                and expected.scheduled_first_pitch is not None
            ):
                normalized_raw["scheduled_first_pitch"] = (
                    expected.scheduled_first_pitch.isoformat()
                )
            if (
                expected is not None
                and not normalized_raw.get("park")
                and not normalized_raw.get("venue")
                and expected.venue is not None
            ):
                normalized_raw["venue"] = expected.venue
        single = {
            "game_date": game_date.isoformat(),
            "captured_at": captured_at.isoformat(),
            "games": [normalized_raw],
        }
        try:
            slate = normalize_lineup_document(
                single,
                game_date=game_date,
                phase="FINAL",
                starter_fallbacks=starter_fallbacks,
            )
            games.append(slate.games[0])
        except (KeyError, TypeError, ValueError) as error:
            issues.append(
                PipelineIssue(
                    stage="normalize_final_lineups",
                    game_id=game_id,
                    reason=str(error),
                    retry="correct_confirmed_lineup",
                    quality_impact="blocked_game",
                )
            )
    return (
        CanonicalSlate(game_date, "FINAL", captured_at, tuple(games)),
        tuple(issues),
        tuple(raw_game_ids),
        frozenset(starter_events),
    )


def _validate_raw_final_causality(raw_games, captured_at, game_date):
    for raw in raw_games:
        if not isinstance(raw, dict):
            continue
        first_pitch = raw.get("scheduled_first_pitch")
        if first_pitch is None and raw.get("first_pitch"):
            first_pitch = (
                f"{game_date.isoformat()}T{raw['first_pitch']}:00+09:00"
            )
        if first_pitch is None:
            continue
        scheduled = datetime.fromisoformat(str(first_pitch))
        if scheduled.utcoffset() is None:
            raise ValueError(
                "final slate scheduled first pitch must be timezone-aware"
            )
        if captured_at >= scheduled:
            raise ValueError(
                "final slate capture must be strictly before every first pitch"
            )


def _validate_slate_causality(slate, *, label):
    for game in slate.games:
        first_pitch = game.scheduled_first_pitch
        if first_pitch is None or first_pitch.utcoffset() is None:
            raise ValueError(
                f"{label} scheduled first pitch must be timezone-aware"
            )
        if slate.captured_at >= first_pitch:
            raise ValueError(
                f"{label} capture must be strictly before every first pitch"
            )


def _validate_prepared_source_causality(source_index, slate):
    first_pitches = tuple(
        game.scheduled_first_pitch for game in slate.games
    )
    for record in source_index.get("records", ()):
        if not isinstance(record, dict) or not record.get("observed_at"):
            continue
        observed_at = datetime.fromisoformat(str(record["observed_at"]))
        if observed_at.utcoffset() is None:
            raise ValueError("prepared source timestamp must be timezone-aware")
        if any(observed_at >= first_pitch for first_pitch in first_pitches):
            raise ValueError(
                "prepared source timestamp must be strictly before "
                "every first pitch"
            )


def _validate_identities(expected, final, player_index, starter_index):
    expected_games = {game.game_id: game for game in expected.games}
    profiles = player_index.get("players", {})
    starter_profiles = starter_index.get("profiles", {})
    issues = []
    for game in final.games:
        previous = expected_games.get(game.game_id)
        reasons = []
        if previous is None:
            reasons.append("game identity is absent from expected slate")
        elif (
            game.away.team_id != previous.away.team_id
            or game.home.team_id != previous.home.team_id
        ):
            reasons.append("team identity changed")
        expected_players = {
            player.player_id: player
            for expected_game in (() if previous is None else (previous,))
            for side in (expected_game.away, expected_game.home)
            for player in side.players
        }
        for side in (game.away, game.home):
            for player in side.players:
                known = profiles.get(player.player_id)
                expected_player = expected_players.get(player.player_id)
                known_name = (
                    known.get("name")
                    if isinstance(known, dict)
                    else expected_player.name if expected_player else None
                )
                if known_name is not None and str(known_name) != player.name:
                    reasons.append(
                        f"player identity mismatch: {player.player_id}"
                    )
        for starter in (game.away_starter, game.home_starter):
            known = starter_profiles.get(starter.player_id)
            if isinstance(known, dict):
                known_name = known.get("name")
                if known_name is not None and str(known_name) != starter.name:
                    reasons.append(
                        f"starter identity mismatch: {starter.player_id}"
                    )
        if reasons:
            issues.append(
                PipelineIssue(
                    stage="validate_identities",
                    game_id=game.game_id,
                    reason="; ".join(sorted(set(reasons))),
                    retry="correct_identity_source",
                    quality_impact="blocked_game",
                )
            )
    return tuple(issues)


def _refresh_requests(final_slate, player_index, starter_index, market):
    players = player_index.get("players", {})
    visual = player_index.get("visual_batters", {})
    starter_profiles = starter_index.get("profiles", {})
    market_games = market.get("games", {})
    market_authority = market.get("authority", {})
    statiz_by_game = {}
    visual_by_game = {}
    naver_games = set()
    missing_market_games = set()
    for game in final_slate.games:
        missing_profiles = tuple(
            player.player_id
            for side in (game.away, game.home)
            for player in side.players
            if not is_complete_hitter_profile(
                players.get(player.player_id, {})
            )
        )
        missing_visual = []
        for team, opponent_starter in (
            (game.away, game.home_starter),
            (game.home, game.away_starter),
        ):
            for player in team.players:
                precomputed, excluded = _precomputed_response_entry(
                    player_index,
                    phase=final_slate.phase,
                    game_id=game.game_id,
                    team_id=team.team_id,
                    player_id=player.player_id,
                    opponent_starter_id=opponent_starter.player_id,
                )
                if (
                    player.player_id not in visual
                    and precomputed is None
                    and not excluded
                ):
                    missing_visual.append(player.player_id)
        missing_visual = tuple(missing_visual)
        if missing_profiles:
            statiz_by_game[game.game_id] = missing_profiles
        if missing_visual:
            visual_by_game[game.game_id] = missing_visual
        if any(
            starter.player_id not in starter_profiles
            for starter in (game.away_starter, game.home_starter)
        ):
            naver_games.add(game.game_id)
        try:
            validate_market_authority(
                market_games[game.game_id],
                market_authority.get(game.game_id),
                game_id=game.game_id,
                away_team_id=game.away.team_id,
                home_team_id=game.home.team_id,
            )
        except (KeyError, TypeError, ValueError):
            missing_market_games.add(game.game_id)
    requests = []
    for source_kind, rows in (
        ("statiz", statiz_by_game),
        ("visual_batter", visual_by_game),
    ):
        for game_id, player_ids in rows.items():
            requests.append(
                RefreshRequest(source_kind, (game_id,), tuple(player_ids))
            )
    if naver_games:
        requests.append(
            RefreshRequest("naver", tuple(sorted(naver_games)), ())
        )
    if missing_market_games:
        requests.append(
            RefreshRequest("market", tuple(sorted(missing_market_games)), ())
        )
    return tuple(requests)


def _refresh_issues_for_request(request, final_slate, prepared):
    if request.source_kind == "statiz":
        profiles = prepared["player-index"].get("players", {})
        return tuple(
            PipelineIssue(
                stage="statiz_delta",
                game_id=game_id,
                player_id=player_id,
                reason="player_cache_miss",
                retry="operator_source_session",
                quality_impact="blocked_missing_hitter_profile",
            )
            for game_id in request.game_ids
            for player_id in request.player_ids
            if not is_complete_hitter_profile(
                profiles.get(player_id, {})
            )
        )
    if request.source_kind == "visual_batter":
        visual = prepared["player-index"].get("visual_batters", {})
        return tuple(
            PipelineIssue(
                stage="visual_batter_delta",
                game_id=game_id,
                player_id=player_id,
                reason="player_cache_miss",
                retry="operator_source_session",
                quality_impact="partial_visual_batter_player",
            )
            for game_id in request.game_ids
            for player_id in request.player_ids
            if player_id not in visual
        )
    if request.source_kind == "market":
        market_games = prepared["market"].get("games", {})
        return tuple(
            PipelineIssue(
                stage="market_delta",
                game_id=game_id,
                reason="market_cache_miss",
                retry="refresh_market",
                quality_impact="blocked_missing_market_thresholds",
            )
            for game_id in request.game_ids
            if game_id not in market_games
        )
    profiles = prepared["starter-index"].get("profiles", {})
    games = {game.game_id: game for game in final_slate.games}
    return tuple(
        PipelineIssue(
            stage="naver_delta",
            game_id=game_id,
            reason="starter_cache_miss",
            retry="none",
            quality_impact="blocked_missing_starter_profile",
        )
        for game_id in request.game_ids
        if any(
            starter.player_id not in profiles
            for starter in (
                games[game_id].away_starter,
                games[game_id].home_starter,
            )
        )
    )


def _failed_refresh(request, error):
    reason = f"{type(error).__name__}: {error}"
    return RefreshResult(
        (),
        tuple(
            PipelineIssue(
                stage=f"{request.source_kind}_delta",
                game_id=game_id,
                reason=reason,
                retry="none",
                quality_impact=f"partial_{request.source_kind}",
            )
            for game_id in request.game_ids
        ),
    )


def _scope_refresh_issues(request, issues):
    scoped = []
    for issue in issues:
        if issue.game_id is not None:
            scoped.append(issue)
            continue
        scoped.extend(
            replace(issue, game_id=game_id)
            for game_id in request.game_ids
        )
    return tuple(scoped)


def _consume_refresh_records(
    cache,
    game_date,
    prepared,
    request,
    records,
    final_slate,
):
    issues = []
    changed = set()
    selected = prepared["source-index"].setdefault("records", [])
    selected_keys = {
        (
            row.get("source_kind"),
            row.get("path"),
            row.get("content_hash"),
        )
        for row in selected
        if isinstance(row, dict)
    }
    for record in records:
        if record.observed_at.utcoffset() is None:
            raise ValueError("refreshed source timestamp must be timezone-aware")
        if any(
            record.observed_at >= game.scheduled_first_pitch
            for game in final_slate.games
        ):
            raise ValueError(
                "refreshed source timestamp must be strictly before "
                "every first pitch"
            )
        document = None
        try:
            document = read_strict_json(
                record.path, label=f"{request.source_kind} refresh"
            )
            _merge_refreshed_document(
                prepared,
                request,
                record,
                document,
                final_slate,
                changed,
            )
        except (KeyError, OSError, TypeError, ValueError) as error:
            affected_game_ids = _refresh_record_game_ids(
                request, record, document
            )
            issues.extend(
                PipelineIssue(
                    stage=f"{request.source_kind}_delta",
                    game_id=game_id,
                    reason=f"refresh record unusable: {error}",
                    retry="refresh_prepared_source",
                    quality_impact=f"partial_{request.source_kind}",
                )
                for game_id in affected_game_ids
            )
            continue
        row = _source_record_dict(record)
        key = (row["source_kind"], row["path"], row["content_hash"])
        if key not in selected_keys:
            selected.append(row)
            selected_keys.add(key)
            changed.add("source-index")
    for name in sorted(changed):
        cache.write(game_date, name, prepared[name])
    return tuple(issues)


def _refresh_record_game_ids(request, record, document):
    requested = set(request.game_ids)
    path_matches = tuple(
        game_id for game_id in request.game_ids if game_id in record.path.parts
    )
    if path_matches:
        return path_matches
    if isinstance(document, Mapping):
        normalized = document.get("normalized")
        if isinstance(normalized, list):
            found = {
                str(row.get("game_id"))
                for row in normalized
                if isinstance(row, Mapping) and row.get("game_id") in requested
            }
            if found:
                return tuple(sorted(found))
    return request.game_ids


def _merge_refreshed_document(
    prepared,
    request,
    record,
    document,
    final_slate,
    changed,
):
    source_kind = request.source_kind
    documents = (document,)
    if source_kind == "statiz":
        profiles = _collect_mapping(
            documents, "player_profiles", "hitters", "players"
        )
        if profiles:
            prepared["player-index"].setdefault("players", {}).update(profiles)
            changed.add("player-index")
        return
    if source_kind == "visual_batter":
        visual = _collect_mapping(documents, "visual_batters", "batters")
        if visual:
            player_index = prepared["player-index"]
            player_index.setdefault("visual_batters", {}).update(visual)
            hashes = player_index.setdefault("visual_source_hashes", {})
            hashes.update(
                {
                    player_id: record.content_hash
                    for player_id in visual
                }
            )
            changed.add("player-index")
        return
    if source_kind == "naver":
        profiles = _collect_mapping(
            documents, "starter_profiles"
        )
        profiles.update(
            _naver_starter_profiles(document, final_slate, request.game_ids)
        )
        games = _collect_mapping(documents, "starter_games")
        if profiles:
            prepared["starter-index"].setdefault("profiles", {}).update(
                profiles
            )
            changed.add("starter-index")
        if games:
            prepared["starter-index"].setdefault("games", {}).update(games)
            changed.add("starter-index")
        return
    if source_kind == "market":
        games = _refreshed_market_games(
            document, final_slate, request.game_ids
        )
        authority = _refreshed_market_authority(
            document, final_slate, request.game_ids
        )
        if games:
            prepared["market"].setdefault("games", {}).update(games)
            prepared["market"].setdefault("authority", {}).update(
                authority
            )
            changed.add("market")
        return
    raise ValueError(f"unsupported refreshed source: {source_kind}")


def _naver_starter_profiles(document, slate, game_ids):
    payload = document.get("payload", document)
    if not isinstance(payload, Mapping):
        return {}
    result = payload.get("result")
    preview = result.get("previewData") if isinstance(result, Mapping) else None
    if not isinstance(preview, Mapping):
        return {}
    games = {game.game_id: game for game in slate.games}
    normalized = document.get("normalized")
    document_game_id = None
    if (
        isinstance(normalized, list)
        and normalized
        and isinstance(normalized[0], Mapping)
    ):
        document_game_id = normalized[0].get("game_id")
    candidates = (
        (str(document_game_id),)
        if document_game_id in games
        else tuple(game_ids)
    )
    profiles = {}
    for game_id in candidates:
        game = games.get(game_id)
        if game is None:
            continue
        for side_name, starter, team_id in (
            ("awayStarter", game.away_starter, game.away.team_id),
            ("homeStarter", game.home_starter, game.home.team_id),
        ):
            raw = preview.get(side_name)
            if not isinstance(raw, Mapping):
                continue
            stats = raw.get("currentSeasonStats")
            if not isinstance(stats, Mapping):
                continue
            identity = {
                "player_id": starter.player_id,
                "team_id": team_id,
                "name": starter.name,
                "handedness": starter.hand,
            }
            profile = normalize_starter_profile(dict(raw), identity)
            profiles[starter.player_id] = profile
    return profiles


def _refreshed_market_games(document, slate, game_ids):
    candidate = document.get("payload", document)
    if not isinstance(candidate, Mapping):
        return {}
    games = candidate.get("games")
    if not isinstance(games, Mapping):
        return {}
    canonical_games = {game.game_id: game for game in slate.games}
    prepared = {}
    for game_id in game_ids:
        source_game_id, row = _market_row_for_game(
            games, canonical_games, game_id
        )
        if isinstance(row, Mapping) and any(
            key in row
            for key in (
                "full_game_total",
                "first_five_total",
                "full_game_handicap",
                "side",
            )
        ):
            prepared[game_id] = _canonical_market_threshold_teams(row)
            continue
        market_snapshot = copy.deepcopy(dict(candidate))
        market_games = dict(games)
        normalized_row = dict(row) if isinstance(row, Mapping) else {}
        for side in ("home", "away"):
            canonical = _canonical_market_team(normalized_row.get(side))
            if canonical is not None:
                normalized_row[side] = canonical
        market_games[source_game_id] = normalized_row
        market_snapshot["games"] = market_games
        try:
            snapshot = build_threshold_snapshot(
                market_snapshot, game_id=source_game_id
            )
        except MarketThresholdError:
            continue
        thresholds = _canonical_market_threshold_teams(
            snapshot["thresholds"]
        )
        side_team_id = _market_snapshot_side_team(row)
        if side_team_id is not None:
            thresholds["side"] = {"team_id": side_team_id}
        prepared[game_id] = thresholds
    return prepared


def _refreshed_market_authority(document, slate, game_ids):
    candidate = document.get("payload", document)
    if not isinstance(candidate, Mapping):
        return {}
    explicit = candidate.get("market_authority")
    if isinstance(explicit, Mapping):
        return {
            game_id: copy.deepcopy(explicit[game_id])
            for game_id in game_ids
            if isinstance(explicit.get(game_id), Mapping)
        }
    games = candidate.get("games")
    if not isinstance(games, Mapping):
        return {}
    canonical_games = {game.game_id: game for game in slate.games}
    fetched_at = candidate.get("metadata", {}).get("fetched_at")
    result = {}
    for game_id in game_ids:
        _source_game_id, row = _market_row_for_game(
            games, canonical_games, game_id
        )
        if not isinstance(row, Mapping):
            continue
        if isinstance(row.get("provenance"), Mapping):
            result[game_id] = copy.deepcopy(row["provenance"])
            continue
        betman = row.get("betman")
        oddsportal = row.get("oddsportal")
        if not isinstance(betman, Mapping) or not isinstance(
            oddsportal, Mapping
        ):
            continue
        betman_fetched_at = betman.get("fetched_at", fetched_at)
        oddsportal_fetched_at = oddsportal.get(
            "fetched_at", fetched_at
        )
        if not isinstance(betman_fetched_at, str) or not isinstance(
            oddsportal_fetched_at, str
        ):
            continue
        betman_hash = canonical_json_hash(betman)
        oddsportal_hash = canonical_json_hash(oddsportal)
        result[game_id] = {
            "fetched_at": max(
                betman_fetched_at,
                oddsportal_fetched_at,
            ),
            "prices_excluded_from_model": True,
            "fields": {
                "full_game_total": {
                    "source_kind": "betman",
                    "content_hash": betman_hash,
                },
                "first_five_total": {
                    "source_kind": "betman",
                    "content_hash": betman_hash,
                },
                "full_game_handicap": {
                    "source_kind": "oddsportal",
                    "content_hash": oddsportal_hash,
                },
                "side": {
                    "source_kind": "oddsportal",
                    "content_hash": oddsportal_hash,
                },
            },
            "sources": {
                "betman": {
                    "fetched_at": betman_fetched_at,
                    "content_hash": betman_hash,
                },
                "oddsportal": {
                    "fetched_at": oddsportal_fetched_at,
                    "content_hash": oddsportal_hash,
                },
            },
        }
    return result


def _market_row_for_game(games, canonical_games, game_id):
    row = games.get(game_id)
    if isinstance(row, Mapping):
        return game_id, row
    game = canonical_games.get(game_id)
    matches = [
        (key, value)
        for key, value in games.items()
        if isinstance(value, Mapping)
        and game is not None
        and _canonical_market_team(value.get("home"))
        == game.home.team_id
        and _canonical_market_team(value.get("away"))
        == game.away.team_id
    ]
    if len(matches) == 1:
        return matches[0]
    return game_id, None


def _market_snapshot_side_team(row):
    oddsportal = row.get("oddsportal")
    if not isinstance(oddsportal, Mapping):
        return None
    moneyline = oddsportal.get("moneyline")
    if not isinstance(moneyline, Mapping):
        return None
    favorite = moneyline.get("favorite")
    if not isinstance(favorite, str):
        return None
    normalized = favorite.casefold().strip()
    if normalized == "home":
        favorite = row.get("home")
    elif normalized == "away":
        favorite = row.get("away")
    return _canonical_market_team(favorite)


def _canonical_market_team(value):
    if not isinstance(value, str):
        return None
    return _TEAM_ALIAS_IDS.get(" ".join(value.casefold().split()))


def _canonical_market_threshold_teams(thresholds):
    result = copy.deepcopy(dict(thresholds))
    for key in ("full_game_handicap", "first_five_handicap", "side"):
        value = result.get(key)
        if not isinstance(value, Mapping):
            continue
        normalized = dict(value)
        canonical = _canonical_market_team(normalized.get("team_id"))
        if canonical is not None:
            normalized["team_id"] = canonical
        result[key] = normalized
    return result


def _calculate_responses(
    final_slate,
    player_index,
    starter_index,
    cache_root,
    *,
    use_cache,
):
    visual = player_index.get("visual_batters", {})
    visual_hashes = player_index.get("visual_source_hashes", {})
    precomputed = player_index.get("precomputed_responses", {})
    precomputed_exclusions = player_index.get(
        "precomputed_response_exclusions", {}
    )
    approved_exclusions = player_index.get(
        "approved_response_exclusions", {}
    )
    starter_profiles = starter_index.get("profiles", {})
    cache = ResponseCache(Path(cache_root))
    responses: dict[str, PlayerResponse] = {}
    aggregates = {}
    issues = []
    recomputes = 0
    cache_metrics = {"reads": 0, "hits": 0, "misses": 0}
    for game in final_slate.games:
        try:
            (
                game_responses,
                game_aggregates,
                game_issues,
                game_recomputes,
                game_cache_metrics,
            ) = _calculate_game_responses(
                final_slate.game_date,
                game,
                visual,
                visual_hashes,
                precomputed,
                precomputed_exclusions,
                approved_exclusions,
                starter_profiles,
                cache,
                use_cache=use_cache,
                cache_metrics=cache_metrics,
            )
        except (KeyError, OSError, TypeError, ValueError) as error:
            issues.append(
                PipelineIssue(
                    stage="calculate_responses",
                    game_id=game.game_id,
                    reason=f"{type(error).__name__}: {error}",
                    retry="refresh_response_source",
                    quality_impact="blocked_game",
                )
            )
            continue
        responses.update(game_responses)
        recomputes += game_recomputes
        issues.extend(game_issues)
        if set(game_aggregates) == {"away", "home"}:
            aggregates[game.game_id] = game_aggregates
        elif not any(
            issue.quality_impact == "blocked_game" for issue in game_issues
        ):
            issues.append(
                PipelineIssue(
                    stage="calculate_responses",
                    game_id=game.game_id,
                    reason="complete response aggregate unavailable",
                    retry="operator_source_session",
                    quality_impact="partial_response_aggregate",
                )
            )
    return responses, aggregates, tuple(issues), recomputes, cache_metrics


def _calculate_game_responses(
    game_date,
    game,
    visual,
    visual_hashes,
    precomputed,
    precomputed_exclusions,
    approved_exclusions,
    starter_profiles,
    cache,
    *,
    use_cache,
    cache_metrics,
):
    responses = {}
    aggregates = {}
    issues = []
    recomputes = 0
    for side_name, team, opponent_starter in (
        ("away", game.away, game.home_starter),
        ("home", game.home, game.away_starter),
    ):
        starter = starter_profiles.get(opponent_starter.player_id)
        if isinstance(starter, dict):
            starter = normalize_starter_profile(
                starter,
                {
                    "player_id": opponent_starter.player_id,
                    "team_id": (
                        game.home.team_id
                        if side_name == "away"
                        else game.away.team_id
                    ),
                    "name": opponent_starter.name,
                    "handedness": opponent_starter.hand,
                },
            )
        fingerprint = None
        team_responses = {}
        slots = {}
        excluded_count = 0
        for player in team.players:
            precomputed_row = None
            excluded = _approved_response_exclusion(
                approved_exclusions,
                game_id=game.game_id,
                team_id=team.team_id,
                player_id=player.player_id,
                opponent_starter_id=opponent_starter.player_id,
            )
            if use_cache and not excluded:
                precomputed_row, excluded = _precomputed_response_entry(
                    {
                        "precomputed_responses": precomputed,
                        "precomputed_response_exclusions": (
                            precomputed_exclusions
                        ),
                    },
                    phase="FINAL" if team.final_lineup else "EXPECTED",
                    game_id=game.game_id,
                    team_id=team.team_id,
                    player_id=player.player_id,
                    opponent_starter_id=opponent_starter.player_id,
                )
            if precomputed_row is not None:
                response = _player_response_from_precomputed(
                    precomputed_row, player.player_id
                )
                responses[
                    f"{game.game_id}:{side_name}:{player.player_id}"
                ] = response
                team_responses[player.player_id] = response
                slots[player.slot] = player.player_id
                continue
            if excluded:
                excluded_count += 1
                continue
            if not isinstance(starter, dict):
                issues.append(
                    PipelineIssue(
                        stage="calculate_responses",
                        game_id=game.game_id,
                        reason=(
                            "starter profile unavailable: "
                            f"{opponent_starter.player_id}"
                        ),
                        retry="refresh_naver",
                        quality_impact="blocked_game",
                    )
                )
                break
            if fingerprint is None:
                fingerprint = starter_fingerprint(starter)
            batter = visual.get(player.player_id)
            if not isinstance(batter, dict):
                issues.append(
                    PipelineIssue(
                        stage="calculate_responses",
                        game_id=game.game_id,
                        player_id=player.player_id,
                        reason="visual response unavailable",
                        retry="operator_source_session",
                        quality_impact="partial_visual_batter_player",
                    )
                )
                continue
            visual_hash = visual_hashes.get(
                player.player_id,
                canonical_json_hash(batter),
            )
            key = response_key(
                batter_id=player.player_id,
                starter_fingerprint=fingerprint,
                visual_source_hash=visual_hash,
            )
            response = None
            if use_cache:
                cache_metrics["reads"] += 1
                try:
                    response = cache.read(game_date, key)
                except FileNotFoundError:
                    cache_metrics["misses"] += 1
                else:
                    cache_metrics["hits"] += 1
            if response is None:
                response = compute_player_response(batter, starter)
                recomputes += 1
                if use_cache:
                    cache.write(
                        game_date,
                        key,
                        response,
                        source_hashes=(visual_hash, fingerprint),
                    )
            responses[
                f"{game.game_id}:{side_name}:{player.player_id}"
            ] = response
            team_responses[player.player_id] = response
            slots[player.slot] = player.player_id
        expected_responses = len(team.players) - excluded_count
        if (
            expected_responses > 0
            and len(team_responses) == expected_responses
        ):
            aggregates[side_name] = aggregate_team_response(
                team_responses, slots
            )
    return (
        responses,
        aggregates,
        tuple(issues),
        recomputes,
        cache_metrics,
    )


def _precomputed_response_entry(
    player_index,
    *,
    phase,
    game_id,
    team_id,
    player_id,
    opponent_starter_id,
):
    responses = player_index.get("precomputed_responses", {})
    exclusions = player_index.get(
        "precomputed_response_exclusions", {}
    )
    phases = (phase,)
    if phase == "FINAL":
        phases = ("FINAL", "EXPECTED")
    for candidate_phase in phases:
        key = _precomputed_response_key(
            candidate_phase, game_id, team_id, player_id
        )
        row = responses.get(key)
        exclusion = exclusions.get(key)
        if row is None and exclusion is None:
            continue
        candidate_starter = (
            row.get("opponent_starter_id")
            if isinstance(row, Mapping)
            else exclusion.get("opponent_starter_id")
            if isinstance(exclusion, Mapping)
            else None
        )
        if candidate_starter != opponent_starter_id:
            continue
        if isinstance(row, Mapping):
            return row, False
        return None, True
    return None, False


def _approved_response_exclusion(
    exclusions,
    *,
    game_id,
    team_id,
    player_id,
    opponent_starter_id,
):
    key = _precomputed_response_key(
        "FINAL", game_id, team_id, player_id
    )
    row = exclusions.get(key)
    return (
        isinstance(row, Mapping)
        and row.get("opponent_starter_id") == opponent_starter_id
    )


def _player_response_from_precomputed(row, expected_player_id):
    player_id = str(row.get("player_id", ""))
    if not player_id or player_id != expected_player_id:
        raise ValueError("precomputed response player identity mismatch")
    pitch_avg = float(row["pitch_avg"])
    velocity_avg = float(row["velocity_avg"])
    pitch_value = row.get("pitch_opportunities")
    if pitch_value is None:
        pitch_value = row["pitch_sample_sum"]
    velocity_value = row.get("velocity_opportunities")
    if velocity_value is None:
        velocity_value = row["velocity_sample_sum"]
    pitch_opportunities = int(pitch_value)
    velocity_opportunities = int(velocity_value)
    if (
        not math.isfinite(pitch_avg)
        or not math.isfinite(velocity_avg)
        or pitch_opportunities < 0
        or velocity_opportunities < 0
    ):
        raise ValueError("precomputed response values are invalid")
    return PlayerResponse(
        player_id=player_id,
        pitch_avg=pitch_avg,
        velocity_avg=velocity_avg,
        pitch_opportunities=pitch_opportunities,
        velocity_opportunities=velocity_opportunities,
        pitch_types=tuple(str(value) for value in row.get("pitch_types", ())),
        velocity_bands=tuple(
            str(value) for value in row.get("velocity_bands", ())
        ),
    )


def _bundle_inputs(
    slate,
    prepared,
    responses,
    fitted_path,
    *,
    final_source_path,
):
    source_index = prepared["source-index"]
    source_records = (
        SourceRecord(
            source_kind="final",
            path=Path(final_source_path),
            observed_at=slate.captured_at,
            statistics_through=None,
            content_hash=_hash_file(Path(final_source_path)),
            freshness_status="fresh",
        ),
        *(
            _source_record_from_dict(row)
            for row in source_index.get("records", ())
            if isinstance(row, Mapping)
        ),
    )
    visual_by_id = {
        response.player_id: response for response in responses.values()
    }
    starter_profiles = {
        player_id: normalize_starter_profile(dict(profile))
        for player_id, profile in prepared["starter-index"].get(
            "profiles", {}
        ).items()
        if isinstance(profile, Mapping)
    }
    return FrozenBundleInputs(
        final_slate=slate,
        hitter_profiles=prepared["player-index"].get("players", {}),
        starter_profiles=starter_profiles,
        bullpen_profiles=prepared["bullpen-index"].get("teams", {}),
        batting_cycles=source_index.get("batting_cycles", {}),
        visual_responses=visual_by_id,
        contexts=source_index.get("contexts", {}),
        thresholds=prepared["market"].get("games", {}),
        market_authority=prepared["market"].get("authority", {}),
        source_records=source_records,
        fitted_path=Path(fitted_path),
    )


def _source_record_from_dict(row):
    observed_at = datetime.fromisoformat(str(row["observed_at"]))
    if observed_at.utcoffset() is None:
        raise ValueError("prepared source timestamp must be timezone-aware")
    statistics_through = row.get("statistics_through")
    return SourceRecord(
        source_kind=str(row["source_kind"]),
        path=Path(row["path"]),
        observed_at=observed_at,
        statistics_through=(
            date.fromisoformat(str(statistics_through))
            if statistics_through is not None
            else None
        ),
        content_hash=str(row["content_hash"]),
        freshness_status=str(row["freshness_status"]),
    )


def _bundle_input_issues(slate, prepared):
    players = prepared["player-index"].get("players", {})
    starters = prepared["starter-index"].get("profiles", {})
    bullpens = prepared["bullpen-index"].get("teams", {})
    cycles = prepared["source-index"].get("batting_cycles", {})
    thresholds = prepared["market"].get("games", {})
    market_authority = prepared["market"].get("authority", {})
    issues = []
    for game in slate.games:
        missing = []
        for side in (game.away, game.home):
            missing.extend(
                f"hitter profile {player.player_id}"
                for player in side.players
                if not is_complete_hitter_profile(
                    players.get(player.player_id, {})
                )
            )
            if side.team_id not in bullpens:
                missing.append(f"bullpen profile {side.team_id}")
            if side.team_id not in cycles:
                missing.append(f"batting cycle {side.team_id}")
        missing.extend(
            f"starter profile {starter.player_id}"
            for starter in (game.away_starter, game.home_starter)
            if starter.player_id not in starters
        )
        if game.game_id not in thresholds:
            missing.append(f"market thresholds {game.game_id}")
        else:
            try:
                validate_market_authority(
                    thresholds[game.game_id],
                    market_authority.get(game.game_id),
                    game_id=game.game_id,
                    away_team_id=game.away.team_id,
                    home_team_id=game.home.team_id,
                )
            except (TypeError, ValueError) as error:
                missing.append(
                    f"market authority {game.game_id}: {error}"
                )
        if missing:
            issues.append(
                PipelineIssue(
                    stage="assemble_frozen_bundle",
                    game_id=game.game_id,
                    reason="unavailable: " + ", ".join(missing),
                    retry="refresh_prepared_source",
                    quality_impact="blocked_game",
                )
            )
    return tuple(issues)


def _baseball_keys(slate, inputs, fitted_path, config_path):
    fitted_hash = _hash_file(Path(fitted_path))
    config_hash = _hash_file(Path(config_path))
    result = {}
    for game in slate.games:
        result[game.game_id] = canonical_json_hash(
            {
                "lineup": _game_identity(game),
                "captured_at": slate.captured_at.isoformat(),
                "hitters": {
                    player.player_id: inputs.hitter_profiles.get(player.player_id)
                    for side in (game.away, game.home)
                    for player in side.players
                },
                "starters": {
                    starter.player_id: inputs.starter_profiles.get(
                        starter.player_id
                    )
                    for starter in (game.away_starter, game.home_starter)
                },
                "bullpens": {
                    team.team_id: inputs.bullpen_profiles.get(team.team_id)
                    for team in (game.away, game.home)
                },
                "cycles": {
                    team.team_id: inputs.batting_cycles.get(team.team_id)
                    for team in (game.away, game.home)
                },
                "responses": {
                    player.player_id: (
                        asdict(inputs.visual_responses[player.player_id])
                        if player.player_id in inputs.visual_responses
                        else None
                    )
                    for side in (game.away, game.home)
                    for player in side.players
                },
                "context": inputs.contexts.get(game.game_id),
                "fitted": fitted_hash,
                "config": config_hash,
            }
        )
    return result


def _project_or_reprice(
    options,
    bundle,
    slate,
    baseball_keys,
    thresholds,
    staging_root,
    metrics,
    bundle_inputs,
    freeze_at,
):
    shared = (
        Path(options.repository_root)
        / "cache"
        / "pregame"
        / "shared"
        / "v2"
    )
    index_path = shared / "index.json"
    empty_index = {
        "schema_version": "pregame-v2-cache-index.v1",
        "baseball_keys": {},
    }
    try:
        index = _read_optional_json(index_path, empty_index)
    except (OSError, UnicodeError, ValueError):
        index = copy.deepcopy(empty_index)
    if (
        index.get("schema_version") != "pregame-v2-cache-index.v1"
        or not isinstance(index.get("baseball_keys"), dict)
    ):
        index = copy.deepcopy(empty_index)
    expected_provenance = _expected_v2_cache_provenance(
        options, bundle
    )
    cached = {}
    for game in slate.games:
        cache_key = index.get("baseball_keys", {}).get(
            baseball_keys[game.game_id]
        )
        if (
            not isinstance(cache_key, str)
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", cache_key)
        ):
            continue
        path = shared / f"{cache_key.removeprefix('sha256:')}.json"
        try:
            artifact = read_strict_json(
                path, label="prepared V2 artifact"
            )
            baseball_input_hash = artifact.get("baseball_input_hash")
            expected_cache_key = _v2_cache_record_key(
                game.game_id,
                baseball_input_hash,
            )
            if cache_key not in {
                expected_cache_key,
                baseball_input_hash,
            }:
                raise ValueError("cached V2 record key mismatch")
            _validate_cached_v2_artifact(
                artifact,
                game=game,
                cache_identity=baseball_input_hash,
                expected_provenance=expected_provenance,
            )
        except (FileNotFoundError, OSError, TypeError, ValueError):
            continue
        cached[game.game_id] = artifact

    missing_games = tuple(
        game for game in slate.games if game.game_id not in cached
    )
    output_date = (
        staging_root / "v2-output" / options.game_date.isoformat()
    )
    output_date.mkdir(parents=True, exist_ok=True)
    games = {}
    artifacts = {}

    if missing_games:
        if len(missing_games) == len(slate.games):
            miss_bundle = bundle
        else:
            miss_slate = replace(slate, games=missing_games)
            miss_inputs = replace(
                bundle_inputs, final_slate=miss_slate
            )
            miss_bundle = build_frozen_bundle(
                miss_inputs,
                staging_root / "v2-miss-input",
                clock=lambda: freeze_at,
            )
        miss_result = project_live_slate(
            manifest_path=miss_bundle.manifest_path,
            fitted_path=options.fitted_path,
            config_path=options.config_path,
            repository_root=miss_bundle.root,
            mode="prospective",
            output_root=(
                staging_root
                / "v2-recompute-output"
                / miss_bundle.frozen_input_hash.removeprefix("sha256:")
            ),
            report_root=(
                staging_root
                / "v2-recompute-reports"
                / miss_bundle.frozen_input_hash.removeprefix("sha256:")
            ),
            v1_root=options.v1_root,
            shadow_start_path=None,
        )
        projected_misses = _load_projected_artifacts(miss_result)
        for game_id, artifact in projected_misses.items():
            artifact = _bind_current_v2_provenance(
                artifact, expected_provenance
            )
            path = output_date / f"{game_id}.json"
            atomic_replace(path, canonical_json_bytes(artifact))
            artifacts[game_id] = artifact
            row = dict(miss_result["games"][game_id])
            row["artifact_path"] = str(path)
            row["artifact_hash"] = artifact["artifact_hash"]
            games[game_id] = row
        for game_id, row in miss_result.get("games", {}).items():
            games.setdefault(game_id, dict(row))
        metrics["v2_baseball_recomputes"] += len(missing_games)

    config = load_config(Path(options.config_path))
    policy = config.market.side_priority.model_dump(mode="python")
    for game in slate.games:
        game_id = game.game_id
        if game_id not in cached:
            continue
        try:
            artifact = reprice_cached_v2_game(
                cached[game_id],
                thresholds[game_id],
                priority_policy=policy,
                priority_context=cached[game_id].get("priority_context"),
            )
            artifact = _bind_current_v2_provenance(
                artifact, expected_provenance
            )
            v1_payload = _validated_v1_payload(
                options.v1_root,
                game,
                bundle.frozen_input_hash,
            )
            artifact["comparison"] = compare_v1_v2(
                v1_payload, artifact
            )
            artifact["artifact_hash"] = canonical_json_hash(
                {
                    key: value
                    for key, value in artifact.items()
                    if key != "artifact_hash"
                }
            )
            path = output_date / f"{game_id}.json"
            atomic_replace(path, canonical_json_bytes(artifact))
            artifacts[game_id] = artifact
            games[game_id] = _projected_game_row(
                game_id, path, artifact
            )
        except (KeyError, OSError, TypeError, ValueError) as error:
            games[game_id] = _blocked_v2_game_row(game_id, error)

    metrics["cache"].update(
        {
            "v2_artifact_hits": len(cached),
            "v2_artifact_misses": len(missing_games),
        }
    )
    metrics["v2_market_retranslations"] = len(cached)
    for game_id, artifact in artifacts.items():
        input_hash = str(artifact["baseball_input_hash"])
        cache_key = _v2_cache_record_key(game_id, input_hash)
        cached_artifact = copy.deepcopy(artifact)
        cached_artifact["artifact_hash"] = canonical_json_hash(
            {
                key: value
                for key, value in cached_artifact.items()
                if key != "artifact_hash"
            }
        )
        atomic_replace(
            shared / f"{cache_key.removeprefix('sha256:')}.json",
            canonical_json_bytes(cached_artifact),
        )
        index.setdefault("baseball_keys", {})[
            baseball_keys[game_id]
        ] = cache_key
    atomic_replace(index_path, canonical_json_bytes(index))
    result = _combined_v2_result(
        options, staging_root, games, artifacts
    )
    return result, artifacts, bool(cached)


def _v2_cache_record_key(game_id, baseball_input_hash):
    return canonical_json_hash(
        {
            "game_id": game_id,
            "baseball_input_hash": baseball_input_hash,
        }
    )


def _expected_v2_cache_provenance(options, bundle):
    manifest = read_strict_json(
        bundle.manifest_path, label="live manifest"
    )
    contract = manifest.get("fitted_contract", {})
    sources = tuple(manifest.get("sources", ()))
    source_hashes = sorted(row.get("sha256") for row in sources)
    # The final snapshot hash includes the per-run freeze timestamp.
    baseball_source_hashes = sorted(
        row.get("sha256")
        for row in sources
        if row.get("source_id")
        not in {"final", "market-thresholds"}
    )
    return {
        "config_hash": _hash_file(Path(options.config_path)),
        "feature_schema_hash": contract.get("feature_schema_hash"),
        "parameter_hash": contract.get("parameter_hash"),
        "fitted_artifact_hash": contract.get("fitted_artifact_hash"),
        "fitted_artifact_revision": _hash_file(Path(options.fitted_path)),
        "manifest_hash": _hash_file(bundle.manifest_path),
        "source_hashes": source_hashes,
        "baseball_source_hashes": baseball_source_hashes,
    }


def _validate_cached_v2_artifact(
    artifact, *, game, cache_identity, expected_provenance
):
    if not isinstance(artifact, Mapping):
        raise ValueError("cached V2 artifact must be an object")
    expected_identity = {
        "schema_version": "v2-live-game.v1",
        "game_id": game.game_id,
        "game_date": game.scheduled_first_pitch.date().isoformat(),
        "mode": "prospective",
        "status": "projected",
        "baseball_input_hash": cache_identity,
    }
    for key, expected in expected_identity.items():
        if artifact.get(key) != expected:
            raise ValueError(f"cached V2 {key} mismatch")
    baseball_hash = canonical_json_hash(
        artifact.get("baseball_projection")
    )
    if (
        artifact.get("baseball_hash") != baseball_hash
        or artifact.get("simulation_hash") != baseball_hash
    ):
        raise ValueError("cached V2 baseball hash mismatch")
    declared_artifact_hash = artifact.get("artifact_hash")
    actual_artifact_hash = canonical_json_hash(
        {
            key: value
            for key, value in artifact.items()
            if key != "artifact_hash"
        }
    )
    if declared_artifact_hash != actual_artifact_hash:
        raise ValueError("cached V2 artifact hash mismatch")
    provenance = artifact.get("provenance")
    if not isinstance(provenance, Mapping):
        raise ValueError("cached V2 provenance is invalid")
    for key in (
        "config_hash",
        "feature_schema_hash",
        "parameter_hash",
        "fitted_artifact_hash",
        "fitted_artifact_revision",
    ):
        if provenance.get(key) != expected_provenance[key]:
            raise ValueError(f"cached V2 {key} mismatch")
    declared_sources = provenance.get("source_hashes", ())
    if (
        not isinstance(declared_sources, list)
        or len(declared_sources)
        != len(expected_provenance["source_hashes"])
        or not all(
            isinstance(value, str)
            and re.fullmatch(r"sha256:[0-9a-f]{64}", value)
            for value in declared_sources
        )
        or declared_sources != sorted(set(declared_sources))
    ):
        raise ValueError("cached V2 source hashes mismatch")


def _bind_current_v2_provenance(artifact, expected):
    result = copy.deepcopy(artifact)
    provenance = result.setdefault("provenance", {})
    for key, value in expected.items():
        if key == "baseball_source_hashes":
            continue
        provenance[key] = copy.deepcopy(value)
    result["artifact_hash"] = canonical_json_hash(
        {
            key: value
            for key, value in result.items()
            if key != "artifact_hash"
        }
    )
    return result


def _projected_game_row(game_id, path, artifact):
    return {
        "game_id": game_id,
        "status": "projected",
        "market_status": artifact["market_evaluation"]["status"],
        "prospective_eligible": True,
        "artifact_path": str(path),
        "artifact_hash": artifact["artifact_hash"],
        "baseball_hash": artifact["baseball_hash"],
        "shadow": {
            "eligible": False,
            "enrolled": False,
            "reason": "shadow_start_unavailable",
        },
    }


def _blocked_v2_game_row(game_id, error):
    return {
        "game_id": game_id,
        "status": "blocked",
        "market_status": "not_evaluated",
        "prospective_eligible": False,
        "artifact_path": None,
        "error": {
            "type": type(error).__name__,
            "message": str(error),
        },
        "shadow": {
            "eligible": False,
            "enrolled": False,
            "reason": "game_blocked",
        },
    }


def _combined_v2_result(options, staging_root, games, artifacts):
    blocked = sum(
        row.get("status") == "blocked" for row in games.values()
    )
    market_partial = sum(
        row.get("status") == "projected"
        and row.get("market_status") != "available"
        for row in games.values()
    )
    result = {
        "schema_version": "v2-live-slate.v1",
        "game_date": options.game_date.isoformat(),
        "mode": "prospective",
        "artifact_root": str(staging_root / "v2-output"),
        "projected": len(artifacts),
        "blocked": blocked,
        "market_partial": market_partial,
        "counts": {
            "projected": len(artifacts),
            "blocked": blocked,
            "market_partial": market_partial,
        },
        "games": games,
    }
    result["slate_hash"] = canonical_json_hash(result)
    slate_path = (
        staging_root
        / "v2-output"
        / options.game_date.isoformat()
        / "slate.json"
    )
    atomic_replace(slate_path, canonical_json_bytes(result))
    result["slate_path"] = str(slate_path)
    return result


def _load_projected_artifacts(v2_result):
    artifacts = {}
    for game_id, row in v2_result.get("games", {}).items():
        if row.get("status") != "projected":
            continue
        artifacts[game_id] = read_strict_json(
            Path(row["artifact_path"]), label="V2 projection artifact"
        )
    return artifacts


def _merge_v2_statuses(game_rows, v2_result):
    for result_key, row in v2_result.get("games", {}).items():
        game_id = row.get("game_id", result_key)
        if game_id not in game_rows:
            continue
        if row.get("status") == "blocked":
            game_rows[game_id]["status"] = "blocked"
            game_rows[game_id]["issues"].append(
                {
                    "stage": "project_v2",
                    "game_id": game_id,
                    "player_id": None,
                    "reason": row.get("error", {}).get(
                        "message", "V2 projection blocked"
                    ),
                    "retry": "inspect_v2_input",
                    "quality_impact": "blocked_game",
                }
            )
        else:
            game_rows[game_id]["v2"] = row


def _analysis_packet(
    game_date,
    frozen_input_hash,
    slate,
    inputs,
    responses,
    aggregates,
    artifacts,
    issues,
    parity,
):
    return {
        "schema_version": "pregame-analysis-packet.v1",
        "game_date": game_date.isoformat(),
        "frozen_input_hash": frozen_input_hash,
        "confirmed_lineups": _lineup_identity(slate),
        "starter_pitch_mixes": {
            starter.player_id: {
                "full_pitch_mix": inputs.starter_profiles[
                    starter.player_id
                ].get("full_pitch_mix", []),
                "top3_velocity_mix": inputs.starter_profiles[
                    starter.player_id
                ].get("top3_velocity_mix", []),
            }
            for game in slate.games
            for starter in (game.away_starter, game.home_starter)
        },
        "hitter_responses": {
            key: asdict(value) for key, value in sorted(responses.items())
        },
        "response_aggregates": aggregates,
        "batting_cycles": inputs.batting_cycles,
        "bullpen": {
            team_id: _bullpen_with_actual_dates(profile)
            for team_id, profile in inputs.bullpen_profiles.items()
        },
        "market_thresholds": inputs.thresholds,
        "v2": artifacts,
        "data_limitations": [issue.to_dict() for issue in issues],
        "parity": parity,
    }


def _analysis_packet_markdown(packet):
    lines = [
        "# Confirmed Lineup Analysis Packet",
        "",
        f"- Game date: {packet['game_date']}",
        f"- Frozen input hash: `{packet['frozen_input_hash']}`",
        f"- Parity: {packet['parity']['status']}",
        "",
        "## Confirmed Lineups",
        "",
        "```json",
        json.dumps(
            packet["confirmed_lineups"],
            ensure_ascii=False,
            sort_keys=True,
            indent=2,
        ),
        "```",
    ]
    for title, key in (
        ("Starter Pitch Mixes", "starter_pitch_mixes"),
        ("Every Hitter Response", "hitter_responses"),
        ("All And Top-Six Aggregates", "response_aggregates"),
        ("Batting Cycles", "batting_cycles"),
        ("Bullpen Dates", "bullpen"),
        ("Market Thresholds", "market_thresholds"),
        ("V2 Output", "v2"),
        ("Data Limitations", "data_limitations"),
    ):
        lines.extend(
            (
                "",
                f"## {title}",
                "",
                "```json",
                json.dumps(
                    packet[key],
                    ensure_ascii=False,
                    sort_keys=True,
                    indent=2,
                ),
                "```",
            )
        )
    return "\n".join(lines) + "\n"


def _bullpen_with_actual_dates(profile):
    return copy.deepcopy(profile)


def _bullpen_date_issues(slate, bullpen_profiles):
    issues = []
    games_by_team = {}
    for game in slate.games:
        games_by_team.setdefault(game.away.team_id, set()).add(game.game_id)
        games_by_team.setdefault(game.home.team_id, set()).add(game.game_id)
    for team_id, game_ids in games_by_team.items():
        profile = bullpen_profiles.get(team_id)
        if not isinstance(profile, Mapping):
            continue
        unavailable = False
        for reliever in profile.get("relievers", ()):
            appearances = (
                reliever.get("recent_appearances")
                if isinstance(reliever, Mapping)
                else None
            )
            if not isinstance(appearances, list) or any(
                not isinstance(row, Mapping) or not row.get("game_date")
                for row in appearances
            ):
                unavailable = True
                break
        if unavailable:
            issues.extend(
                PipelineIssue(
                    stage="write_analysis_packet",
                    game_id=game_id,
                    reason="bullpen appearance date unavailable",
                    retry="refresh_bullpen_ledger",
                    quality_impact="partial_bullpen_dates",
                )
                for game_id in sorted(game_ids)
            )
    return tuple(issues)


def _write_pipeline_run(run):
    payload = {
        "schema_version": "pregame-pipeline-run.v1",
        "status": run.status,
        "run_id": run.run_id,
        "game_date": run.game_date.isoformat(),
        "staging_root": str(run.staging_root),
        "games": run.games,
        "counts": run.counts,
        "metrics": run.metrics,
        "parity": run.parity,
        "baseball_hashes": run.baseball_hashes,
        "threshold_hashes": run.threshold_hashes,
        "v2_counts": run.v2_counts,
        "hitter_count": run.hitter_count,
        "generated_at": run.generated_at,
        "publication": run.publication,
    }
    atomic_replace(
        run.staging_root / "pipeline-run.json", canonical_json_bytes(payload)
    )


def _bundle_source_hashes(root):
    return {
        name: _hash_file(Path(root) / name)
        for name in (
            "final-snapshot.json",
            "baseball-evidence.json",
            "visual-response.json",
            "game-context.json",
            "thresholds.json",
        )
    }


def _load_parity_state(root):
    path = Path(root) / "cache" / "pregame" / "shared" / "parity-state.json"
    payload = _read_optional_json(
        path,
        {
            "schema_version": "pregame-parity-state.v1",
            "passed_final_dates": [],
        },
    )
    if payload.get("schema_version") != "pregame-parity-state.v1":
        raise ValueError("parity state schema mismatch")
    dates = payload.get("passed_final_dates")
    if not isinstance(dates, list) or any(
        not isinstance(value, str) for value in dates
    ):
        raise ValueError("parity state dates must be a list of strings")
    if len(dates) != len(set(dates)):
        raise ValueError("parity state contains duplicate successful dates")
    for value in dates:
        try:
            parsed = date.fromisoformat(value)
        except ValueError as error:
            raise ValueError("parity state contains an invalid date") from error
        if parsed.isoformat() != value:
            raise ValueError("parity state dates must be canonical ISO dates")
    if not path.exists():
        atomic_replace(path, canonical_json_bytes(payload))
    return payload


def _effective_parity_verify(requested, passed_final_dates):
    if requested:
        return True
    parsed = [date.fromisoformat(value) for value in passed_final_dates]
    consecutive = all(
        newer - older == timedelta(days=1)
        for older, newer in zip(parsed, parsed[1:])
    )
    return len(parsed) < 5 or not consecutive


def _record_passed_date(root, state, game_date):
    _record_parity_result(root, state, game_date, passed=True)


def _record_parity_result(root, state, game_date, *, passed):
    value = game_date.isoformat()
    dates = state["passed_final_dates"]
    if not passed:
        dates[:] = []
    elif value in dates:
        pass
    elif (
        not dates
        or game_date - date.fromisoformat(dates[-1])
        == timedelta(days=1)
    ):
        dates.append(value)
    else:
        dates[:] = [value]
    path = Path(root) / "cache" / "pregame" / "shared" / "parity-state.json"
    atomic_replace(path, canonical_json_bytes(state))


def _validated_v1_payload(v1_root, game, frozen_input_hash):
    if v1_root is None:
        return None
    root = Path(v1_root).resolve(strict=True)
    candidates = [
        root / f"{game.game_id}.json",
        *root.glob(f"*/{game.game_id}.json"),
    ]
    existing = []
    for candidate in candidates:
        if not candidate.exists():
            continue
        resolved = candidate.resolve(strict=True)
        if not resolved.is_relative_to(root) or not resolved.is_file():
            raise ValueError("V1 input escapes V1 root")
        existing.append(resolved)
    existing = tuple(dict.fromkeys(existing))
    if len(existing) > 1:
        raise ValueError(f"multiple V1 inputs exist: {game.game_id}")
    if not existing:
        return None
    path = existing[0]
    return validate_v1_binding(
        read_strict_json(path, label="V1 comparison input"),
        game_identity=game,
        frozen_input_hash=frozen_input_hash,
    )


def _v1_status(v1_root, games, frozen_input_hash):
    if not games:
        return "blocked"
    if v1_root is None:
        return "v1_input_required"
    return load_v1_root(
        v1_root,
        game_ids=tuple(game.game_id for game in games),
        frozen_input_hash=frozen_input_hash,
        game_identities=games,
    ).status


def _slate_without_blocked(slate, game_rows):
    return CanonicalSlate(
        slate.game_date,
        slate.phase,
        slate.captured_at,
        tuple(
            game
            for game in slate.games
            if game_rows[game.game_id]["status"] != "blocked"
        ),
    )


def _apply_issues(game_rows, issues, *, blocking):
    for issue in issues:
        if issue.game_id not in game_rows:
            continue
        row = game_rows[issue.game_id]
        row["issues"].append(issue.to_dict())
        if blocking or issue.quality_impact.startswith("blocked"):
            row["status"] = "blocked"
        elif row["status"] == "completed":
            row["status"] = "partial"


def _game_counts(game_rows):
    return {
        status: sum(row["status"] == status for row in game_rows.values())
        for status in ("completed", "blocked", "partial")
    }


def _issues_for_game(issues, game_id):
    return tuple(issue for issue in issues if issue.game_id == game_id)


def _lineup_identity(slate):
    return {
        game.game_id: _game_identity(game)
        for game in sorted(slate.games, key=lambda row: row.game_id)
    }


def _game_identity(game: CanonicalGame):
    return {
        "game_id": game.game_id,
        "away_team_id": game.away.team_id,
        "home_team_id": game.home.team_id,
        "away_starter": asdict(game.away_starter),
        "home_starter": asdict(game.home_starter),
        "away_lineup": [asdict(player) for player in game.away.players],
        "home_lineup": [asdict(player) for player in game.home.players],
        "scheduled_first_pitch": game.scheduled_first_pitch.isoformat(),
        "venue": game.venue,
    }


def _source_record_dict(record):
    return {
        "source_kind": record.source_kind,
        "path": str(record.path),
        "observed_at": record.observed_at.isoformat(),
        "statistics_through": (
            record.statistics_through.isoformat()
            if record.statistics_through
            else None
        ),
        "content_hash": record.content_hash,
        "freshness_status": record.freshness_status,
    }


def _load_source_documents(records, game_date):
    documents = []
    for record in records:
        try:
            payload = read_strict_json(record.path, label="pregame source")
        except (OSError, ValueError):
            continue
        payload = dict(payload)
        payload["_source_kind"] = record.source_kind
        payload["_source_hash"] = record.content_hash
        documents.append(
            _normalize_local_source_document(
                payload, record.source_kind
            )
        )
    _merge_exact_bullpen_dates(documents, game_date)
    return tuple(documents)


def _collect_mapping(documents, *keys):
    result = {}
    for document in documents:
        for key in keys:
            value = document.get(key)
            if isinstance(value, dict):
                result.update(value)
        payload = document.get("payload")
        if isinstance(payload, dict):
            for key in keys:
                value = payload.get(key)
                if isinstance(value, dict):
                    result.update(value)
    return result


def _collect_starter_profiles(documents):
    profiles = {}
    for document in documents:
        containers = [document]
        if isinstance(document.get("payload"), dict):
            containers.append(document["payload"])
        for container in containers:
            for key in (
                "starter_profiles",
                "starters",
                "response_starter_profiles",
            ):
                candidates = container.get(key)
                if not isinstance(candidates, Mapping):
                    continue
                for player_id, row in candidates.items():
                    legacy_mix = (
                        isinstance(row, Mapping)
                        and isinstance(row.get("pitch_mix"), list)
                        and bool(row["pitch_mix"])
                    )
                    dual_mix = (
                        isinstance(row, Mapping)
                        and isinstance(row.get("full_pitch_mix"), list)
                        and bool(row["full_pitch_mix"])
                        and isinstance(
                            row.get(
                                "top3_velocity_mix",
                                row.get("top_three_velocity_mix"),
                            ),
                            list,
                        )
                        and bool(
                            row.get(
                                "top3_velocity_mix",
                                row.get("top_three_velocity_mix"),
                            )
                        )
                    )
                    if (
                        not isinstance(row, Mapping)
                        or not (legacy_mix or dual_mix)
                    ):
                        continue
                    normalized = normalize_starter_profile(
                        copy.deepcopy(dict(row))
                    )
                    normalized.setdefault("player_id", str(player_id))
                    profiles[str(player_id)] = {
                        **profiles.get(str(player_id), {}),
                        **normalized,
                    }
    return profiles


def _prepare_player_index(slate, documents):
    players = _collect_mapping(documents, "player_profiles", "hitters")
    visual = _collect_mapping(documents, "visual_batters", "batters")
    precomputed = _collect_mapping(
        documents, "precomputed_responses"
    )
    exclusions = _collect_mapping(
        documents, "precomputed_response_exclusions"
    )
    approved_exclusions = _collect_mapping(
        documents, "approved_response_exclusions"
    )
    hashes = {
        player_id: canonical_json_hash(row)
        for player_id, row in visual.items()
        if isinstance(row, dict)
    }
    identities = {}
    for game in slate.games:
        for side in (game.away, game.home):
            for player in side.players:
                identities[player.player_id] = {
                    "player_id": player.player_id,
                    "name": player.name,
                    "team_id": side.team_id,
                    "slot": player.slot,
                }
    return (
        players,
        identities,
        visual,
        hashes,
        precomputed,
        exclusions,
        approved_exclusions,
    )


def _collect_market_games(documents, slate):
    result = {}
    game_ids = tuple(game.game_id for game in slate.games)
    for document in documents:
        if document.get("_source_kind") != "market":
            continue
        prepared = document.get("market_games")
        if isinstance(prepared, dict):
            result.update(prepared)
        games = document.get("games")
        if isinstance(games, dict):
            result.update(
                _refreshed_market_games(document, slate, game_ids)
            )
    return result


def _collect_market_authority(documents, slate):
    result = {}
    game_ids = tuple(game.game_id for game in slate.games)
    for document in documents:
        if document.get("_source_kind") != "market":
            continue
        prepared = document.get("market_authority")
        if isinstance(prepared, dict):
            result.update(copy.deepcopy(prepared))
        rows = document.get("games")
        if isinstance(rows, Mapping):
            for game_id in game_ids:
                row = rows.get(game_id)
                if (
                    isinstance(row, Mapping)
                    and isinstance(row.get("provenance"), Mapping)
                ):
                    result[game_id] = copy.deepcopy(row["provenance"])
    return result


def _normalize_local_source_document(document, source_kind):
    result = dict(document)
    schema = str(result.get("schema_version", ""))
    if schema == "baseball-evidence-bundle.v1":
        players = {}
        starters = {}
        bullpens = {}
        cycles = {}
        for game in result.get("games", ()):
            if not isinstance(game, Mapping):
                continue
            for side_name in ("away", "home"):
                side = game.get(side_name)
                if not isinstance(side, Mapping):
                    continue
                hitters = side.get("hitters")
                if isinstance(hitters, Mapping):
                    for row in hitters.get("players", ()):
                        if isinstance(row, Mapping) and row.get("player_id"):
                            players[str(row["player_id"])] = dict(row)
                starter = side.get("starter")
                if isinstance(starter, Mapping):
                    identity = starter.get("identity")
                    profile = starter.get("profile")
                    if (
                        isinstance(identity, Mapping)
                        and identity.get("player_id")
                        and isinstance(profile, Mapping)
                    ):
                        player_id = str(identity["player_id"])
                        normalized = dict(profile)
                        normalized.setdefault("player_id", player_id)
                        starters[player_id] = normalized
                bullpen = side.get("bullpen")
                if isinstance(bullpen, Mapping) and bullpen.get("team_id"):
                    bullpens[str(bullpen["team_id"])] = copy.deepcopy(
                        dict(bullpen)
                    )
                cycle = side.get("batting_cycle")
                if isinstance(cycle, Mapping) and cycle.get("team_id"):
                    cycles[str(cycle["team_id"])] = copy.deepcopy(
                        dict(cycle)
                    )
        result["player_profiles"] = players
        result["starter_profiles"] = starters
        result["bullpen_profiles"] = bullpens
        result["batting_cycles"] = cycles
    elif schema == "raw-response-evidence.v1":
        batters = result.get("batters")
        starters = result.get("starters")
        exclusions = result.get("approved_exclusions")
        if not isinstance(batters, Mapping):
            raise ValueError("raw response batters must be an object")
        if not isinstance(starters, Mapping):
            raise ValueError("raw response starters must be an object")
        if not isinstance(exclusions, list):
            raise ValueError("raw response exclusions must be a list")
        result["visual_batters"] = copy.deepcopy(dict(batters))
        result["response_starter_profiles"] = copy.deepcopy(
            dict(starters)
        )
        approved = {}
        for row in exclusions:
            if not isinstance(row, Mapping):
                raise ValueError(
                    "raw response exclusion must be an object"
                )
            required = (
                "game_id",
                "team_id",
                "player_id",
                "opponent_starter_id",
            )
            if any(not row.get(key) for key in required):
                raise ValueError(
                    "raw response exclusion identity is incomplete"
                )
            key = _precomputed_response_key(
                "FINAL",
                str(row["game_id"]),
                str(row["team_id"]),
                str(row["player_id"]),
            )
            approved[key] = copy.deepcopy(dict(row))
        result["approved_response_exclusions"] = approved
    elif schema in {
        "visual-response-bundle.v1",
        "visual-response-expected.v3",
        "kbo-confirmed-visual-response.v1",
    }:
        responses, exclusions = _precomputed_response_rows(result)
        result["precomputed_responses"] = responses
        result["precomputed_response_exclusions"] = exclusions
    elif schema == "game-context-bundle.v1":
        result["contexts"] = {
            str(row["game_id"]): copy.deepcopy(dict(row["context"]))
            for row in result.get("games", ())
            if isinstance(row, Mapping)
            and row.get("game_id")
            and isinstance(row.get("context"), Mapping)
        }
    elif schema == "market-thresholds-bundle.v1":
        result["market_games"] = {
            str(row["game_id"]): copy.deepcopy(dict(row["thresholds"]))
            for row in result.get("games", ())
            if isinstance(row, Mapping)
            and row.get("game_id")
            and isinstance(row.get("thresholds"), Mapping)
        }
        result["market_authority"] = {
            str(row["game_id"]): copy.deepcopy(dict(row["provenance"]))
            for row in result.get("games", ())
            if isinstance(row, Mapping)
            and row.get("game_id")
            and isinstance(row.get("provenance"), Mapping)
        }
    result["_source_kind"] = source_kind
    return result


def _precomputed_response_rows(document):
    schema = str(document.get("schema_version", ""))
    phase = (
        "EXPECTED"
        if schema == "visual-response-expected.v3"
        else "FINAL"
    )
    responses = {}
    exclusions = {}
    if schema == "visual-response-bundle.v1":
        team_rows = []
        for game in document.get("games", ()):
            if not isinstance(game, Mapping) or not game.get("game_id"):
                continue
            for side_name in ("away", "home"):
                side = game.get(side_name)
                if isinstance(side, Mapping):
                    team_rows.append(
                        (
                            str(game["game_id"]),
                            str(side.get("team_id", "")),
                            side,
                        )
                    )
    else:
        team_rows = []
        teams = document.get("teams")
        if isinstance(teams, Mapping):
            for team_name, team in teams.items():
                if not isinstance(team, Mapping) or not team.get("game_id"):
                    continue
                team_id = _canonical_market_team(str(team_name))
                team_rows.append(
                    (
                        str(team["game_id"]),
                        team_id or str(team_name),
                        team,
                    )
                )
    for game_id, team_id, team in team_rows:
        opponent = team.get("opposing_starter")
        opponent_id = (
            str(opponent["player_id"])
            if isinstance(opponent, Mapping) and opponent.get("player_id")
            else None
        )
        for row in team.get("players", ()):
            if not isinstance(row, Mapping) or not row.get("player_id"):
                continue
            player_id = str(row["player_id"])
            key = _precomputed_response_key(
                phase, game_id, team_id, player_id
            )
            normalized = copy.deepcopy(dict(row))
            normalized["player_id"] = player_id
            normalized["opponent_starter_id"] = opponent_id
            responses[key] = normalized
        for row in team.get("excluded_samples", ()):
            if not isinstance(row, Mapping) or not row.get("player_id"):
                continue
            player_id = str(row["player_id"])
            key = _precomputed_response_key(
                phase, game_id, team_id, player_id
            )
            exclusions[key] = {
                "player_id": player_id,
                "opponent_starter_id": opponent_id,
                "reason": str(
                    row.get("reason", "approved_sample_exclusion")
                ),
            }
    return responses, exclusions


def _precomputed_response_key(phase, game_id, team_id, player_id):
    return f"{phase}:{game_id}:{team_id}:{player_id}"


def _merge_exact_bullpen_dates(documents, game_date):
    usage_by_team = {}
    for document in documents:
        if document.get("schema_version") != "kbo-bullpen-pregame.v2":
            continue
        teams = document.get("teams")
        if not isinstance(teams, Mapping):
            continue
        for team_name, team in teams.items():
            if not isinstance(team, Mapping):
                continue
            team_id = _canonical_market_team(str(team_name)) or str(team_name)
            by_name = usage_by_team.setdefault(team_id, {})
            for reliever in team.get("relievers", ()):
                if (
                    isinstance(reliever, Mapping)
                    and reliever.get("name")
                    and isinstance(reliever.get("usage"), Mapping)
                ):
                    by_name[str(reliever["name"])] = reliever["usage"]
    for document in documents:
        profiles = document.get("bullpen_profiles")
        if not isinstance(profiles, Mapping):
            continue
        for team_id, profile in profiles.items():
            if not isinstance(profile, dict):
                continue
            usages = usage_by_team.get(str(team_id), {})
            for reliever in profile.get("relievers", ()):
                if not isinstance(reliever, dict):
                    continue
                exact_usage = usages.get(str(reliever.get("name", "")), {})
                recent = reliever.get("recent_appearances")
                if not isinstance(recent, list):
                    continue
                for ordinal, appearance in enumerate(recent):
                    if (
                        not isinstance(appearance, Mapping)
                        or appearance.get("game_date")
                        or not isinstance(appearance.get("days_ago"), int)
                    ):
                        continue
                    candidates = []
                    for value, usage in exact_usage.items():
                        if not isinstance(usage, Mapping):
                            continue
                        try:
                            appearance_date = date.fromisoformat(str(value))
                        except ValueError:
                            continue
                        if (
                            (game_date - appearance_date).days
                            == appearance["days_ago"]
                            and usage.get("pitches")
                            == appearance.get("pitches")
                        ):
                            candidates.append(appearance_date.isoformat())
                    if len(candidates) == 1:
                        normalized = dict(appearance)
                        normalized["game_date"] = candidates[0]
                        recent[ordinal] = normalized


def _source_record_from_cached_snapshot(snapshot):
    path = Path(getattr(snapshot, "path"))
    envelope = read_strict_json(path, label="Naver source snapshot")
    fetched_at = envelope.get("fetched_at")
    if not fetched_at:
        raise ValueError("Naver source snapshot is missing fetched_at")
    observed_at = datetime.fromisoformat(str(fetched_at))
    if observed_at.utcoffset() is None:
        raise ValueError("Naver source timestamp must be timezone-aware")
    return SourceRecord(
        source_kind="naver",
        path=path,
        observed_at=observed_at,
        statistics_through=_naver_statistics_through(
            envelope.get("payload")
        ),
        content_hash=_hash_file(path),
        freshness_status="fresh",
    )


def _cached_naver_records(cache, game_date, game_ids):
    records = []
    for game_id in game_ids:
        if not cache.exists("naver", game_date, game_id, "preview"):
            continue
        envelope = cache.read("naver", game_date, game_id, "preview")
        path = cache.path_for("naver", game_date, game_id, "preview")
        records.append(
            SourceRecord(
                source_kind="naver",
                path=path,
                observed_at=envelope.fetched_at,
                statistics_through=_naver_statistics_through(
                    envelope.payload
                ),
                content_hash=_hash_file(path),
                freshness_status="fresh",
            )
        )
    return tuple(records)


_NAVER_STATISTICS_DATE_FIELDS = {
    "sourceasof",
    "statdate",
    "statisticsdate",
    "statisticsthrough",
    "statsdate",
    "statsthrough",
}

_NAVER_STATISTICS_CONTAINERS = {
    "currentseasonstats",
}


def _naver_statistics_through(payload):
    declared_dates = []

    def visit(value, *, inside_statistics=False):
        if isinstance(value, Mapping):
            for key, child in value.items():
                normalized_key = re.sub(
                    r"[^a-z0-9]", "", str(key).casefold()
                )
                if (
                    (
                        normalized_key in _NAVER_STATISTICS_DATE_FIELDS
                        or normalized_key == "gday"
                        and inside_statistics
                    )
                    and child not in (None, "")
                ):
                    declared_dates.append(
                        _parse_naver_statistics_date(child)
                    )
                else:
                    visit(
                        child,
                        inside_statistics=(
                            inside_statistics
                            or normalized_key
                            in _NAVER_STATISTICS_CONTAINERS
                        ),
                    )
        elif isinstance(value, (list, tuple)):
            for child in value:
                visit(child, inside_statistics=inside_statistics)

    visit(payload)
    return min(declared_dates) if declared_dates else None


def _parse_naver_statistics_date(value):
    text = str(value).strip()
    if re.fullmatch(r"\d{8}", text):
        return datetime.strptime(text, "%Y%m%d").date()
    try:
        return date.fromisoformat(text)
    except ValueError:
        try:
            return datetime.fromisoformat(text).date()
        except ValueError as error:
            raise ValueError(
                f"invalid Naver statistical coverage date: {value!r}"
            ) from error


def _payload_timestamp(payload):
    metadata = payload.get("metadata", {}) if isinstance(payload, dict) else {}
    for value in (
        payload.get("observed_at") if isinstance(payload, dict) else None,
        payload.get("fetched_at") if isinstance(payload, dict) else None,
        metadata.get("fetched_at") if isinstance(metadata, dict) else None,
    ):
        if value:
            parsed = datetime.fromisoformat(str(value))
            if parsed.utcoffset() is None:
                raise ValueError("market timestamp must be timezone-aware")
            return parsed
    return datetime.now(KST)


def _read_optional_json(path, default):
    try:
        return read_strict_json(Path(path))
    except FileNotFoundError:
        return copy.deepcopy(default)


def _hash_file(path):
    return "sha256:" + hashlib.sha256(Path(path).read_bytes()).hexdigest()
