"""Strict lifecycle manifests and dual-version live artifact readers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
import ctypes
from datetime import date, datetime, timedelta
import errno
import hashlib
import json
import math
import os
from pathlib import Path
import random
import re
import secrets
import stat
import subprocess
import sys
from typing import Any


ACCEPTANCE_SCHEMA = "repeated-error-calibration-acceptance.v1"
APPROVAL_SCHEMA = "repeated-error-calibration-approval.v1"
EVALUATOR_SCHEMA = "repeated-error-calibration-evaluator.v1"
LIVE_GAME_SCHEMAS = frozenset({"v2-live-game.v1", "v2-live-game.v2"})
LIVE_SLATE_SCHEMAS = frozenset({"v2-live-slate.v1", "v2-live-slate.v2"})
LIFECYCLE_STATES = frozenset(
    {
        "legacy_uncalibrated",
        "replay_accepted",
        "shadow_monitoring",
        "promotion_eligible",
    }
)
COMPONENTS = ("first_five", "handoff", "run_conversion")
DECISIONS = (*COMPONENTS, "combined")
DECISION_STATUSES = frozenset({"passed", "deferred", "failed"})
REPLAY_SCHEMA = "calibration-replay-manifest.v1"
REPLAY_ROW_SCHEMA = "calibration-replay-row.v1"
REPLAY_VARIANTS = {
    "baseline": (),
    "first-five": ("first_five",),
    "handoff": ("handoff",),
    "run-conversion": ("run_conversion",),
    "combined": COMPONENTS,
}
_RENAME_EXCL = 0x00000004
_RENAME_NOREPLACE = 0x00000001
_REPLAY_MANIFEST_FIELDS = frozenset({
    "schema_version", "variant", "active_components", "created_at",
    "config_sha256", "fitted_sha256", "compiler_commit", "simulator_commit",
    "model_revision", "seed", "artifact_lineage", "paired_baseline_sha256",
    "snapshot_identity_sha256", "candidate_n", "eligible_n", "excluded_n",
    "exclusions", "rows", "rows_file_sha256", "sha256",
})
_REPLAY_ROW_FIELDS = frozenset({
    "schema_version", "variant", "active_components", "game_id", "game_date",
    "scheduled_first_pitch", "identity", "artifact_sha256",
    "source_sha256", "feature_lineage", "scores", "score_array_sha256",
    "late_draws_sha256", "market_products", "handoff", "provenance",
    "paired_baseline_row_sha256", "sha256",
})
_REPLAY_IDENTITY_FIELDS = frozenset({
    "snapshot_sha256", "source_sha256", "feature_lineage_sha256",
    "source_reference_map_sha256",
    "config_sha256", "fitted_sha256", "game_id", "game_date",
    "scheduled_first_pitch", "home_team", "away_team", "model_revision", "seed",
})
_FEATURE_LINEAGE_FIELDS = frozenset({"schema_version", "families", "sha256"})
_FEATURE_FAMILIES = ("starter", "offense", "bullpen", "handoff", "context", "market")
_FEATURE_FAMILY_FIELDS = frozenset({
    "material", "input_sha256", "fields", "sources",
})
_FEATURE_SOURCE_FIELDS = frozenset({
    "source_id", "source_kind", "source_sha256", "as_of", "evidence_class",
})
_SOURCE_REFERENCE_FIELDS = frozenset({
    "source_id", "source_kind", "source_sha256", "as_of",
})
_FEATURE_SOURCE_KINDS = {
    "starter": frozenset({"final_snapshot", "baseball_evidence"}),
    "offense": frozenset({
        "final_snapshot", "baseball_evidence", "visual_response",
    }),
    "bullpen": frozenset({"baseball_evidence"}),
    "handoff": frozenset({"baseball_evidence"}),
    "context": frozenset({"game_context"}),
    "market": frozenset({"market_thresholds"}),
}
_FEATURE_REQUIRED_SOURCE_KINDS = {
    "starter": frozenset({"final_snapshot", "baseball_evidence"}),
    "offense": frozenset({"final_snapshot", "baseball_evidence"}),
    "bullpen": frozenset({"baseball_evidence"}),
    "handoff": frozenset({"baseball_evidence"}),
    "context": frozenset({"game_context"}),
    "market": frozenset({"market_thresholds"}),
}
_PREGAME_EVIDENCE_CLASS_BY_SOURCE_KIND = {
    kind: "immutable_pregame"
    for kinds in _FEATURE_SOURCE_KINDS.values()
    for kind in kinds
}
_EVIDENCE_CLASS_BY_SOURCE_KIND = {
    **_PREGAME_EVIDENCE_CLASS_BY_SOURCE_KIND,
    "official_postgame": "hindsight_only",
}
_STARTER_FIELDS = frozenset({
    "collapse_probability", "command_suppression", "exit_before_4",
    "exit_before_5", "exit_before_6", "expected_batters_faced",
    "expected_bb_hbp", "expected_bf", "expected_h", "expected_hits",
    "expected_home_runs", "expected_hr", "expected_ip", "expected_outs",
    "expected_runs", "expected_so", "expected_strikeouts",
    "expected_walks_hbp", "pitch_mix_adjustment", "pitch_mix_uncertainty",
    "pitcher_only_damage_ratio", "pitcher_only_ratio_bounds_status",
    "pitcher_only_traffic_ratio", "role", "role_prior_expected_outs",
    "starter_id", "traffic_survivor", "uncertainty",
})
_COLLAPSE_PATH_FIELDS = frozenset({
    "command_suppression", "hit_heavy", "hr_heavy", "mixed_collapse",
    "traffic_survivor", "walk_heavy",
})
_OFFENSE_FIELDS = frozenset({
    "conversion_mean", "damage_mean", "first_five_runs",
    "full_lineup_expected_runs", "traffic_mean", "uncertainty",
})
_OFFENSE_LINEAGE_FIELDS = frozenset({
    "digest", "fitted_artifact_hash", "schema_version", "team_id",
})
_BULLPEN_FIELDS = frozenset({
    "bridge_runs", "entry_band", "late_runs", "late_tail_risk",
    "late_tail_sigma", "uncertainty",
})
_HANDOFF_FIELDS = frozenset({
    "artifact_sha256", "confidence", "residual_cluster_increment_runs",
    "residual_mean_delta_runs", "residual_sigma_delta",
    "residual_upper_tail_probability", "status",
})
_CONTEXT_FIELDS = frozenset({
    "damage_multiplier", "traffic_multiplier", "uncertainty",
})
_MARKET_THRESHOLD_FIELDS = frozenset({
    "thresholds", "thresholds.away", "thresholds.home",
    "thresholds.first_five_total", "thresholds.full_game_total",
    "thresholds.full_game_handicap.line",
    "thresholds.full_game_handicap.team_id", "thresholds.matchup.away",
    "thresholds.matchup.home", "thresholds.moneyline.away",
    "thresholds.moneyline.home", "thresholds.betman.first_five_total",
    "thresholds.betman.full_game_total", "thresholds.side.team_id",
    "thresholds.oddsportal.full_game_handicap.away_minus_1_5",
    "thresholds.oddsportal.full_game_handicap.away_plus_1_5",
    "thresholds.oddsportal.full_game_handicap.home_minus_1_5",
    "thresholds.oddsportal.full_game_handicap.home_plus_1_5",
    "thresholds.oddsportal.market_favorite",
    "thresholds.oddsportal.moneyline.away",
    "thresholds.oddsportal.moneyline.home",
    "thresholds.oddsportal.no_vig_probability.away",
    "thresholds.oddsportal.no_vig_probability.home",
})
_PRIORITY_GUARDRAIL_FIELDS = frozenset({
    "full_game_bullpen_tail_advantage", "late_bullpen_tail_risk_threshold",
    "minimum_bullpen_confidence", "newcomer_max_outs",
    "newcomer_max_pitch_mix_opportunities", "starter_survival_minimum_edge",
    "starter_uncertainty_threshold", "weak_under_edge_ceiling",
})
_CONVERSION_COMPONENTS = frozenset({
    "conversion_lift", "damage_lift", "ground_ball_double_play_exposure",
    "runner_advancement", "top_six_adjacency",
    "top_six_extra_base_hit_density", "traffic_lift",
})
_CONVERSION_COMPONENT_FIELDS = frozenset({
    "connected_pairs", "eligible", "lineup_break_count", "observed",
    "opportunities", "prior", "value",
})
_CONVERSION_SIDE_FIELDS = frozenset({
    "activation_threshold", "confidence", "conversion_support_score",
    "minimum_confidence", "response_active", "support_threshold", "supported",
})
_CONVERSION_COVERAGE_FIELDS = frozenset({
    "effective_plate_appearances", "lineup_size", "visual_players",
})
_CONVERSION_AGGREGATION_FIELDS = frozenset({
    "first_five_handicap", "first_five_total_over", "full_game_handicap",
    "full_game_side", "full_game_total_over", "total_under",
})
_SCORE_FIELDS = frozenset({"first_five_total_mean", "full_game_total_mean"})
_MARKET_PRODUCT_FIELDS = frozenset({
    "product_id", "selected_event", "selected_probability", "probabilities",
    "line", "response_active", "priority_eligible_without_conversion", "retained",
})
_REPLAY_HANDOFF_FIELDS = frozenset({
    "team_id", "expected_starter_outs", "bridge_mean", "bridge_q90",
    "bridge_draw_count", "bridge_draws_sha256",
})
_REPLAY_PROVENANCE_FIELDS = frozenset({
    "compiler_commit", "simulator_commit", "model_revision", "fitted_provenance",
    "authoritative_source_references",
})
_FITTED_PROVENANCE_FIELDS = frozenset({
    "feature_schema_hash", "fitted_artifact_hash", "model_version",
    "parameter_hash", "pitcher_only_ratio_bounds_sample_size",
    "pitcher_only_ratio_bounds_status",
})
_SHA256 = re.compile(r"^sha256:[0-9a-f]{64}$")
_COMMIT = re.compile(r"^[0-9a-f]{40}$")
_MAX_CALIBRATION_AGE_DAYS = 36_500
_ACCEPTANCE_FIELDS = frozenset(
    {
        "schema_version",
        "created_at",
        "official_result_sha256",
        "config_sha256",
        "baseline_sha256",
        "cohort_sha256",
        "compiler_commit",
        "simulator_commit",
        "model_revision",
        "evaluator_schema_version",
        "implementation_revision",
        "decisions",
        "sha256",
    }
)
_EVALUATION_ACCEPTANCE_FIELDS = _ACCEPTANCE_FIELDS | {"evaluation"}
_EXPECTED_FIELDS = frozenset(
    {
        "artifact_sha256",
        "source_sha256",
        "official_result_sha256",
        "config_sha256",
        "baseline_sha256",
        "cohort_sha256",
        "compiler_commit",
        "simulator_commit",
        "model_revision",
        "evaluator_schema_version",
        "implementation_revision",
    }
)
_DECISION_FIELDS = frozenset(
    {"status", "artifact_sha256", "metrics_sha256"}
)
_EVALUATION_FIELDS = frozenset({
    "implementation_revision", "bootstrap", "date_windows",
    "official_result_lineage", "replay_roots", "cohorts", "metrics",
    "lifecycle", "combined_replay_decision",
})
_BOOTSTRAP_FIELDS = frozenset({
    "seed", "resamples", "confidence_level", "interval", "resampling_unit",
})
_DATE_WINDOW_FIELDS = frozenset({"start", "end"})
_OFFICIAL_RESULT_LINEAGE_FIELDS = frozenset({
    "publications", "publication_sha256", "publication_count", "game_count",
    "excluded_publications", "excluded_games", "excluded_publication_count",
    "excluded_game_count",
})
_OFFICIAL_PUBLICATION_FIELDS = frozenset({
    "game_date", "publication_sha256", "checksum_manifest_sha256", "game_ids",
    "excluded_game_ids",
})
_OFFICIAL_EXCLUDED_PUBLICATION_FIELDS = (
    _OFFICIAL_PUBLICATION_FIELDS | {"reason"}
)
_OFFICIAL_EXCLUDED_GAME_FIELDS = frozenset({
    "game_date", "game_id", "publication_sha256", "reason",
})
_REPLAY_ROOT_LINEAGE_FIELDS = frozenset({
    "variant", "sha256", "rows_file_sha256", "snapshot_identity_sha256",
    "config_sha256", "fitted_sha256", "compiler_commit", "simulator_commit",
    "model_revision", "seed", "artifact_lineage", "candidate_n", "eligible_n",
    "excluded_n", "exclusions", "rows",
})
_REPLAY_ROOT_ROW_FIELDS = frozenset({
    "game_id", "game_date", "scheduled_first_pitch", "sha256", "home_team",
    "away_team", "product_ids", "late_draws_sha256", "score_array_sha256",
})
_METRIC_ROW_IDENTITY_FIELDS = frozenset({
    "game_id", "game_date", "baseline_row_sha256", "candidate_row_sha256",
})
_MARKET_METRIC_ROW_IDENTITY_FIELDS = (
    _METRIC_ROW_IDENTITY_FIELDS | {"product_id"}
)
_HANDOFF_POPULATION_IDENTITY_FIELDS = _METRIC_ROW_IDENTITY_FIELDS | {
    "team_id", "baseline_late_draws_sha256", "candidate_late_draws_sha256",
}
_CONVERSION_POPULATION_IDENTITY_FIELDS = _MARKET_METRIC_ROW_IDENTITY_FIELDS | {
    "baseline_raw_probability_sha256", "candidate_raw_probability_sha256",
    "baseline_brier_sha256", "candidate_brier_sha256",
    "baseline_score_array_sha256", "candidate_score_array_sha256",
}
_COHORT_FIELDS = frozenset({
    "phase", "available_game_ids", "included_game_ids", "exclusions",
    "denominators", "candidate_exclusion_gate", "diagnostic_slices",
    "cohort_sha256",
})
_COHORT_DENOMINATOR_FIELDS = frozenset({
    "available_games", "baseline_eligible_games", "paired_games",
    "candidate_specific_exclusions", "candidate_specific_exclusion_rate",
})
_EXCLUSION_GATE_FIELDS = frozenset({"passed", "maximum", "actual"})
_COMPONENT_REPORT_FIELDS = frozenset({
    "component", "status", "phases", "gates",
})
_FIRST_FIVE_REPORT_FIELDS = _COMPONENT_REPORT_FIELDS | {"diagnostic_slices"}
_OMITTED_COMPONENT_REPORT_FIELDS = frozenset({"component", "status", "reason"})
_ACCEPTANCE_PHASE_WINDOWS = {
    "initial_validation": (date(2026, 3, 1), date(2026, 6, 18)),
    "frozen_replay": (date(2026, 6, 19), date(2026, 9, 8)),
}
_APPROVAL_FIELDS = frozenset(
    {
        "schema_version",
        "created_at",
        "acceptance_sha256",
        "approved_components",
        "approved_by",
        "sha256",
    }
)
_LIFECYCLE_FIELDS = frozenset(
    {
        "schema_version",
        "states",
        "combined_replay_decision",
        "acceptance_sha256",
        "approval_sha256",
        "acceptance_manifest",
        "approval_manifest",
        "expected_lineage",
        "promotion_eligible",
    }
)
_V2_GAME_FIELDS = frozenset(
    {
        "schema_version",
        "game_id",
        "game_date",
        "scheduled_first_pitch",
        "mode",
        "status",
        "market_status",
        "provenance",
        "calibration_lineage",
        "calibration_lifecycle",
        "calibration_evidence",
        "diagnostics",
        "baseball_hash",
        "baseball_input_hash",
        "draw_hash",
        "simulation_hash",
        "baseball_projection",
        "market_evaluation",
        "comparison",
        "priority_context",
        "quality",
        "data_quality",
        "response_detail",
    }
)
_V2_BLOCKED_GAME_FIELDS = frozenset(
    {
        "schema_version",
        "game_id",
        "game_date",
        "scheduled_first_pitch",
        "mode",
        "status",
        "market_status",
        "provenance",
        "calibration_lineage",
        "error",
    }
)
_LINEAGE_FIELDS = frozenset(
    {
        "schema_version",
        "config_sha256",
        "source_sha256",
        "artifact_sha256",
        "acceptance_sha256",
        "approval_sha256",
    }
)
_COMPACT_LIFECYCLE_FIELDS = frozenset(
    {"schema_version", "states", "combined_replay_decision"}
)
_V2_SLATE_FIELDS = frozenset(
    {
        "schema_version",
        "game_date",
        "mode",
        "artifact_root",
        "projected",
        "blocked",
        "market_partial",
        "counts",
        "games",
        "shadow",
        "slate_hash",
    }
)
_V2_SLATE_PROJECTED_ROW_FIELDS = frozenset(
    {
        "game_id",
        "status",
        "market_status",
        "prospective_eligible",
        "artifact_path",
        "artifact_hash",
        "artifact_schema_version",
        "baseball_hash",
        "draw_hash",
        "data_quality",
        "shadow",
    }
)
_V2_SLATE_BLOCKED_ROW_FIELDS = frozenset(
    {
        "game_id",
        "status",
        "market_status",
        "prospective_eligible",
        "artifact_path",
        "artifact_hash",
        "artifact_schema_version",
        "error",
        "shadow",
    }
)
_HANDOFF_RUNTIME_FIELDS = frozenset(
    {
        "status",
        "residual_mean_delta_runs",
        "residual_sigma_delta",
        "residual_upper_tail_probability",
        "residual_cluster_increment_runs",
        "confidence",
        "evidence",
        "artifact_sha256",
    }
)
_HANDOFF_EVIDENCE_FIELDS = frozenset(
    {
        "completed_innings",
        "projected_handoff_inning",
        "expected_outs_remaining",
        "tier_mixture_inning",
        "early_entry",
        "window_as_of",
        "source_as_of",
        "season_role_quality_as_of",
        "workload_window",
        "inherited_runner_window",
        "eligible_bridge_relief_count",
        "eligible_player_ids",
        "candidate_pair",
        "replacement_quality_drop",
        "inherited_runner_sample",
        "inherited_runner_fields_observed",
        "inherited_runner_rate",
        "inherited_runner_prior_source",
        "base_bridge_mean_runs",
        "base_bridge_uncertainty",
    }
)
_HANDOFF_CANDIDATE_FIELDS = frozenset(
    {
        "player_id",
        "role",
        "tier",
        "component_quality",
        "availability_probability",
        "average_entry_inning",
        "workload_pitches_previous_3_days",
        "inherited_runner_appearances_previous_30_days",
        "recent_entered_with_runners",
        "recent_inherited_runners_scored",
        "season_inherited_runners",
        "season_inherited_runners_scored",
        "inherited_runner_fields_observed",
        "inherited_runner_prior_source",
        "shrunk_inherited_runner_rate",
        "window_as_of",
        "prior_only",
    }
)
_HANDOFF_WINDOW_FIELDS = frozenset({"start", "end", "as_of"})
_HANDOFF_ROLE_TIERS = {
    "closer": "A",
    "fireman": "A",
    "high_leverage": "A",
    "primary_setup": "A",
    "setup": "A",
    "trusted_bridge": "B",
    "middle": "C",
    "long": "C",
    "bulk": "C",
    "conditional": "C",
    "mop_up": "D",
    "low_leverage": "D",
}


def canonical_json_bytes(value: Mapping[str, Any]) -> bytes:
    """Return canonical manifest bytes without the storage newline."""

    materialized = _json_value(value, "value")
    try:
        return json.dumps(
            materialized,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError, OverflowError) as error:
        raise ValueError("value is not canonical JSON") from error


def canonical_json_hash(value: Mapping[str, Any], *, omit_sha256=False) -> str:
    payload = dict(_mapping(value, "value"))
    if omit_sha256:
        payload.pop("sha256", None)
    return "sha256:" + hashlib.sha256(canonical_json_bytes(payload)).hexdigest()


def build_paired_cohort(
    baseline_rows: Sequence[Mapping[str, Any]],
    candidate_rows: Sequence[Mapping[str, Any]],
    official_rows: Sequence[Mapping[str, Any]],
    *,
    phase: str,
) -> dict[str, Any]:
    """Join one candidate to its baseline and official outcomes by game."""

    if phase not in {"initial_validation", "frozen_replay"}:
        raise ValueError("paired cohort phase is invalid")
    baseline = _unique_game_rows(baseline_rows, "baseline")
    candidate = _unique_game_rows(candidate_rows, "candidate")
    official = _unique_game_rows(official_rows, "official")
    available_ids = sorted(
        set(baseline) | set(candidate) | set(official),
        key=lambda game_id: _cohort_sort_key(
            baseline.get(game_id) or candidate.get(game_id) or official[game_id]
        ),
    )
    included: list[str] = []
    pairs: list[dict[str, Any]] = []
    exclusions: list[dict[str, str]] = []
    diagnostic_ids: list[str] = []
    diagnostic_available_ids: list[str] = []
    baseline_eligible = 0
    candidate_specific = 0
    for game_id in available_ids:
        base = baseline.get(game_id)
        result = official.get(game_id)
        contender = candidate.get(game_id)
        tags = () if result is None else result.get("repeated_error_tags", ())
        is_diagnostic = (
            isinstance(tags, Sequence)
            and not isinstance(tags, (str, bytes))
            and bool(tags)
        )
        if is_diagnostic:
            diagnostic_available_ids.append(game_id)
        if base is None:
            exclusions.append({"game_id": game_id, "reason": "baseline_missing"})
            continue
        if result is None:
            exclusions.append({"game_id": game_id, "reason": "official_result_missing"})
            continue
        baseline_eligible += 1
        if contender is None:
            candidate_specific += 1
            exclusions.append({"game_id": game_id, "reason": "candidate_missing"})
            continue
        if base.get("game_date") != result.get("game_date"):
            raise ValueError("official result identity does not match baseline")
        if base.get("game_date") != contender.get("game_date"):
            raise ValueError("candidate game identity does not match baseline")
        if _plain_identity(base.get("identity")) != _plain_identity(
            contender.get("identity")
        ):
            raise ValueError("candidate immutable identity does not match baseline")
        _validate_paired_product_and_team_identity(base, contender, result)
        included.append(game_id)
        if is_diagnostic:
            diagnostic_ids.append(game_id)
        pairs.append(
            {
                "game_id": game_id,
                "game_date": str(base["game_date"]),
                "baseline": deepcopy(dict(base)),
                "candidate": deepcopy(dict(contender)),
                "official": deepcopy(dict(result)),
            }
        )
    exclusion_rate = (
        candidate_specific / baseline_eligible if baseline_eligible else 0.0
    )
    material = {
        "phase": phase,
        "available_game_ids": available_ids,
        "included_game_ids": included,
        "exclusions": exclusions,
    }
    return {
        **material,
        "pairs": pairs,
        "denominators": {
            "available_games": len(available_ids),
            "baseline_eligible_games": baseline_eligible,
            "paired_games": len(included),
            "candidate_specific_exclusions": candidate_specific,
            "candidate_specific_exclusion_rate": exclusion_rate,
        },
        "candidate_exclusion_gate": {
            "passed": baseline_eligible > 0 and exclusion_rate <= 0.10,
            "maximum": 0.10,
            "actual": exclusion_rate,
        },
        "diagnostic_slices": {
            "repeated_error": {
                "available_game_ids": diagnostic_available_ids,
                "available_row_count": len(diagnostic_available_ids),
                "game_ids": diagnostic_ids,
                "row_count": len(diagnostic_ids),
                "acceptance_gate": False,
            }
        },
        "cohort_sha256": canonical_json_hash(material),
    }


def chronological_blocks(
    rows: Sequence[Mapping[str, Any]],
    *,
    block_count: int,
    minimum_rows: int,
) -> list[dict[str, Any]]:
    """Split sorted rows into exact near-equal chronological blocks."""

    if type(block_count) is not int or block_count <= 0:
        raise ValueError("block_count must be a positive integer")
    if type(minimum_rows) is not int or minimum_rows <= 0:
        raise ValueError("minimum_rows must be a positive integer")
    ordered = sorted((dict(row) for row in rows), key=_cohort_sort_key)
    if len(ordered) < block_count * minimum_rows:
        raise ValueError("chronological block floor is not met")
    width, remainder = divmod(len(ordered), block_count)
    blocks = []
    offset = 0
    for index in range(block_count):
        size = width + (1 if index < remainder else 0)
        members = ordered[offset : offset + size]
        offset += size
        blocks.append(
            {
                "index": index + 1,
                "row_count": len(members),
                "start": {
                    "game_date": str(members[0]["game_date"]),
                    "game_id": str(members[0]["game_id"]),
                },
                "end": {
                    "game_date": str(members[-1]["game_date"]),
                    "game_id": str(members[-1]["game_id"]),
                },
                "game_ids": [str(row["game_id"]) for row in members],
            }
        )
    return blocks


def paired_bootstrap_interval(
    rows: Sequence[Mapping[str, Any]],
    *,
    baseline_key: str,
    candidate_key: str,
    seed: int,
    resamples: int = 2000,
) -> dict[str, Any]:
    """Return a fixed-seed game-clustered paired mean-delta interval."""

    if type(resamples) is not int or resamples != 2000:
        raise ValueError("paired bootstrap requires exactly 2,000 resamples")
    if type(seed) is not int or isinstance(seed, bool):
        raise ValueError("paired bootstrap seed must be an integer")
    grouped: dict[str, list[float]] = {}
    for row in rows:
        game_id = row.get("game_id")
        if type(game_id) is not str or not game_id:
            raise ValueError("paired bootstrap row game_id is invalid")
        baseline = _finite_metric(row.get(baseline_key), baseline_key)
        candidate = _finite_metric(row.get(candidate_key), candidate_key)
        grouped.setdefault(game_id, []).append(candidate - baseline)
    if not grouped:
        raise ValueError("paired bootstrap requires at least one game")
    game_ids = sorted(grouped)
    observed = [value for game_id in game_ids for value in grouped[game_id]]
    rng = random.Random(seed)
    estimates = []
    for _ in range(resamples):
        sampled = [rng.choice(game_ids) for _ in game_ids]
        values = [value for game_id in sampled for value in grouped[game_id]]
        estimates.append(sum(values) / len(values))
    estimates.sort()
    return {
        "point_estimate": sum(observed) / len(observed),
        "lower": _percentile(estimates, 0.025),
        "upper": _percentile(estimates, 0.975),
        "confidence_level": 0.95,
        "interval": "two_sided_percentile",
        "resamples": resamples,
        "seed": seed,
        "resampling_unit": "game",
        "game_count": len(game_ids),
        "row_count": len(observed),
    }


def _unique_game_rows(
    rows: Sequence[Mapping[str, Any]], label: str
) -> dict[str, Mapping[str, Any]]:
    result: dict[str, Mapping[str, Any]] = {}
    for raw in rows:
        if not isinstance(raw, Mapping):
            raise ValueError(f"{label} rows must contain mappings")
        game_id = raw.get("game_id")
        if type(game_id) is not str or not game_id:
            raise ValueError(f"{label} game_id is invalid")
        if game_id in result:
            raise ValueError(f"{label} contains duplicate game_id")
        result[game_id] = raw
    return result


def _plain_identity(value: Any) -> Any:
    if not isinstance(value, Mapping):
        raise ValueError("replay row identity must be a mapping")
    return json.loads(canonical_json_bytes(value))


def _validate_paired_product_and_team_identity(base, contender, result):
    identity = _mapping(base.get("identity"), "baseline replay identity")
    if "home_team" not in identity and "away_team" not in identity:
        return
    _closed(identity, _REPLAY_IDENTITY_FIELDS, "baseline replay identity")
    home = _text(identity["home_team"], "baseline home team")
    away = _text(identity["away_team"], "baseline away team")
    if home == away:
        raise ValueError("baseline replay team identity is invalid")
    contender_identity = _mapping(
        contender.get("identity"), "candidate replay identity"
    )
    if (
        contender_identity.get("home_team") != home
        or contender_identity.get("away_team") != away
    ):
        raise ValueError("candidate replay team identity does not match baseline")
    if result.get("home_team") != home or result.get("away_team") != away:
        raise ValueError("official team identity does not match replay")
    baseline_products = _paired_products(base.get("market_products"))
    candidate_products = _paired_products(contender.get("market_products"))
    if not baseline_products or set(candidate_products) != set(baseline_products):
        raise ValueError("candidate replay product identities do not match baseline")
    immutable_fields = ["line"]
    if contender.get("active_components") == ["run_conversion"]:
        immutable_fields.append("priority_eligible_without_conversion")
    for product_id, product in baseline_products.items():
        candidate_product = candidate_products[product_id]
        for field in immutable_fields:
            if field in product or field in candidate_product:
                if (
                    field not in product
                    or field not in candidate_product
                    or canonical_json_bytes({"value": product[field]})
                    != canonical_json_bytes({"value": candidate_product[field]})
                ):
                    raise ValueError(
                        f"candidate replay product immutable {field} changed"
                    )
    expected_teams = {home, away}
    for label, row in (("baseline", base), ("candidate", contender)):
        handoff = row.get("handoff")
        if type(handoff) is not list:
            raise ValueError(f"{label} replay handoff team identity is invalid")
        teams = {
            item.get("team_id")
            for item in handoff
            if isinstance(item, Mapping)
        }
        if len(handoff) != 2 or teams != expected_teams:
            raise ValueError(f"{label} replay handoff team identity is invalid")


def _paired_products(value):
    if type(value) is not list:
        raise ValueError("replay market products must be a list")
    result = {}
    for item in value:
        if not isinstance(item, Mapping):
            raise ValueError("replay market product identity is invalid")
        product_id = item.get("product_id")
        if type(product_id) is not str or not product_id or product_id in result:
            raise ValueError("replay market product identity is invalid or duplicate")
        result[product_id] = item
    return result


def _cohort_sort_key(row: Mapping[str, Any]) -> tuple[str, str, str]:
    return (
        str(row.get("game_date", "")),
        str(row.get("game_id", "")),
        str(row.get("product_id", "")),
    )


def _finite_metric(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be numeric")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{label} must be finite")
    return result


def _percentile(values: Sequence[float], quantile: float) -> float:
    if not values:
        raise ValueError("percentile requires values")
    position = (len(values) - 1) * quantile
    lower = int(math.floor(position))
    upper = int(math.ceil(position))
    if lower == upper:
        return float(values[lower])
    weight = position - lower
    return float(values[lower] * (1.0 - weight) + values[upper] * weight)


def replay_variant_components(variant: str) -> tuple[str, ...]:
    """Return the only component set permitted for an evaluation variant."""

    if type(variant) is not str or variant not in REPLAY_VARIANTS:
        raise ValueError("repeated-error replay variant is invalid")
    return tuple(REPLAY_VARIANTS[variant])


def compile_repeated_error_replay(
    *,
    variant: str,
    config: Path,
    fitted: Path,
    frozen_pregame_root: Path,
    active_artifacts: Mapping[str, Path | None],
    seed: int,
    output_root: Path,
) -> dict[str, Any]:
    """Compile immutable evaluation-only rows from final pregame snapshots."""

    from .config import load_config_bytes
    from .live_input import compile_live_game
    from .live_pipeline import _discover_games, _jsonable
    from .live_priors import load_live_prior_snapshot

    components = replay_variant_components(variant)
    artifacts = _validated_replay_artifact_paths(active_artifacts, components)
    if type(seed) is not int or isinstance(seed, bool):
        raise ValueError("replay seed must be an integer")
    config_path = Path(config)
    fitted_path = Path(fitted)
    pregame_root = Path(frozen_pregame_root)
    config_bytes = config_path.read_bytes()
    fitted_bytes = fitted_path.read_bytes()
    config_value = load_config_bytes(config_bytes, source=str(config_path))
    priors, fitted_payload = load_live_prior_snapshot(fitted_bytes, config_value)
    parsed_artifacts = _load_replay_artifacts(artifacts, config_value)
    compiler_commit = _replay_compiler_revision()
    simulator_commit = _path_revision(Path(__file__).with_name("simulation.py"))
    config_sha256 = _hash_bytes(config_bytes)
    fitted_sha256 = _hash_bytes(fitted_bytes)
    authoritative = _load_authoritative_frozen_snapshots(pregame_root)
    baseline_rows: list[dict[str, Any]] = []
    candidate_rows: list[dict[str, Any]] = []
    baseline_exclusions: list[dict[str, str]] = []
    candidate_exclusions: list[dict[str, str]] = []
    generated_at_values: list[str] = []
    for record in authoritative["ordered_snapshots"]:
        snapshot_sha256 = record["snapshot_sha256"]
        if record["status"] == "invalid":
            exclusions = deepcopy(record["exclusions"])
            baseline_exclusions.extend(exclusions)
            candidate_exclusions.extend(deepcopy(exclusions))
            continue
        bundle = record["bundle"]
        generated_at_values.append(bundle.manifest.generated_at.isoformat())
        games = _discover_games(bundle)
        for _ordinal, game in games:
            game_id = str(game.get("game_id", ""))
            try:
                compiled = compile_live_game(
                    game, bundle, priors, config_value, "replay"
                )
                baseline = _compile_replay_row(
                    game=game,
                    compiled=compiled,
                    config=config_value,
                    fitted_payload=fitted_payload,
                    priors=priors,
                    variant="baseline",
                    components=(),
                    parsed_artifacts={},
                    seed=seed,
                    snapshot_sha256=snapshot_sha256,
                    config_sha256=config_sha256,
                    fitted_sha256=fitted_sha256,
                    compiler_commit=compiler_commit,
                    simulator_commit=simulator_commit,
                    source_references=_compiled_source_references(
                        bundle, game, compiled.source_hashes
                    ),
                )
                baseline_rows.append(baseline)
            except (OSError, TypeError, ValueError) as error:
                exclusion = {
                    "game_id": game_id or "invalid-game-id",
                    "reason": f"baseline_compile_failed:{type(error).__name__}",
                }
                baseline_exclusions.append(exclusion)
                candidate_exclusions.append(exclusion)
                continue
            if variant == "baseline":
                candidate_rows.append(baseline)
            else:
                try:
                    candidate = _compile_replay_row(
                        game=game,
                        compiled=compiled,
                        config=config_value,
                        fitted_payload=fitted_payload,
                        priors=priors,
                        variant=variant,
                        components=components,
                        parsed_artifacts=parsed_artifacts,
                        seed=seed,
                        snapshot_sha256=snapshot_sha256,
                        config_sha256=config_sha256,
                        fitted_sha256=fitted_sha256,
                        compiler_commit=compiler_commit,
                        simulator_commit=simulator_commit,
                        source_references=_compiled_source_references(
                            bundle, game, compiled.source_hashes
                        ),
                    )
                    candidate["paired_baseline_row_sha256"] = baseline["sha256"]
                    candidate["sha256"] = canonical_json_hash(
                        candidate, omit_sha256=True
                    )
                    candidate_rows.append(candidate)
                except (OSError, TypeError, ValueError) as error:
                    candidate_exclusions.append({
                        "game_id": game_id or "invalid-game-id",
                        "reason": f"candidate_compile_failed:{type(error).__name__}",
                    })
    created_at = (
        max(generated_at_values)
        if generated_at_values
        else _revision_timestamp(compiler_commit)
    )
    common = {
        "created_at": created_at,
        "config_sha256": config_sha256,
        "fitted_sha256": fitted_sha256,
        "compiler_commit": compiler_commit,
        "simulator_commit": simulator_commit,
        "model_revision": str(priors.model_version),
        "seed": seed,
    }
    baseline_manifest = _replay_manifest(
        rows=baseline_rows,
        exclusions=baseline_exclusions,
        variant="baseline",
        components=(),
        artifact_lineage={name: None for name in COMPONENTS},
        paired_baseline_sha256=None,
        common=common,
    )
    manifest = (
        baseline_manifest
        if variant == "baseline"
        else _replay_manifest(
            rows=candidate_rows,
            exclusions=candidate_exclusions,
            variant=variant,
            components=components,
            artifact_lineage=_artifact_lineage(parsed_artifacts),
            paired_baseline_sha256=baseline_manifest["sha256"],
            common=common,
        )
    )
    _write_replay_root(
        Path(output_root), manifest, candidate_rows,
        frozen_pregame_root=pregame_root,
    )
    return manifest


def load_repeated_error_replay_root(
    root: Path, *, frozen_pregame_root: Path
) -> dict[str, Any]:
    """Load and checksum-verify one immutable replay publication."""

    path = Path(root)
    flags = (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    try:
        descriptor = os.open(path, flags)
    except OSError as error:
        raise ValueError("replay publication root is invalid") from error
    try:
        files = _read_replay_publication_files(descriptor)
    finally:
        os.close(descriptor)
    authoritative_inventory = _load_authoritative_frozen_snapshots(
        Path(frozen_pregame_root)
    )
    return _validate_replay_publication_bytes(
        files["manifest.json"],
        files["rows.jsonl"],
        authoritative_inventory=authoritative_inventory,
    )


def _validate_replay_publication_bytes(
    manifest_bytes, rows_bytes, *, authoritative_inventory
):
    manifest = _strict_json_object(manifest_bytes, "replay manifest")
    _closed(manifest, _REPLAY_MANIFEST_FIELDS, "replay manifest")
    if manifest.get("schema_version") != REPLAY_SCHEMA:
        raise ValueError("replay manifest schema is invalid")
    if canonical_json_hash(manifest, omit_sha256=True) != manifest.get("sha256"):
        raise ValueError("replay manifest checksum mismatch")
    components = replay_variant_components(str(manifest.get("variant")))
    if manifest.get("active_components") != list(components):
        raise ValueError("replay manifest active component set is invalid")
    _aware_datetime(manifest["created_at"], "replay created_at")
    for field in (
        "config_sha256", "fitted_sha256", "snapshot_identity_sha256",
        "rows_file_sha256",
    ):
        _hash(manifest[field], f"replay {field}")
    _commit_hash(manifest["compiler_commit"], "replay compiler_commit")
    _commit_hash(manifest["simulator_commit"], "replay simulator_commit")
    _text(manifest["model_revision"], "replay model_revision")
    if type(manifest["seed"]) is not int or isinstance(manifest["seed"], bool):
        raise ValueError("replay seed is invalid")
    for field in ("candidate_n", "eligible_n", "excluded_n"):
        if type(manifest[field]) is not int or manifest[field] < 0:
            raise ValueError(f"replay {field} is invalid")
    if manifest["candidate_n"] != manifest["eligible_n"] + manifest["excluded_n"]:
        raise ValueError("replay denominator counts are inconsistent")
    _validate_replay_artifact_lineage(
        manifest["artifact_lineage"], components=components
    )
    paired_baseline = manifest["paired_baseline_sha256"]
    if manifest["variant"] == "baseline":
        if paired_baseline is not None:
            raise ValueError("baseline replay cannot name a paired baseline")
    else:
        _hash(paired_baseline, "replay paired_baseline_sha256")
    exclusions = manifest["exclusions"]
    if type(exclusions) is not list or len(exclusions) != manifest["excluded_n"]:
        raise ValueError("replay exclusions do not match excluded_n")
    exclusion_game_ids = set()
    for exclusion in exclusions:
        item = _mapping(exclusion, "replay exclusion")
        _closed(item, frozenset({"game_id", "reason"}), "replay exclusion")
        game_id = _text(item["game_id"], "replay exclusion game_id")
        if game_id in exclusion_game_ids:
            raise ValueError("replay exclusion game identity is duplicate")
        exclusion_game_ids.add(game_id)
        _text(item["reason"], "replay exclusion reason")
    if _hash_bytes(rows_bytes) != manifest.get("rows_file_sha256"):
        raise ValueError("replay rows file checksum mismatch")
    rows = []
    for line in rows_bytes.splitlines():
        if not line:
            continue
        row = _strict_json_object(line, "replay row")
        _closed(row, _REPLAY_ROW_FIELDS, "replay row")
        if row.get("schema_version") != REPLAY_ROW_SCHEMA:
            raise ValueError("replay row schema is invalid")
        if row.get("variant") != manifest["variant"]:
            raise ValueError("replay row variant mismatch")
        if row.get("active_components") != manifest["active_components"]:
            raise ValueError("replay row active component mismatch")
        if canonical_json_hash(row, omit_sha256=True) != row.get("sha256"):
            raise ValueError("replay row checksum mismatch")
        _validate_replay_row(
            row,
            manifest,
            authoritative_snapshots=authoritative_inventory["snapshots"],
        )
        rows.append(row)
    if len(rows) != manifest["eligible_n"]:
        raise ValueError("replay rows do not match eligible_n")
    row_game_ids = {row["game_id"] for row in rows}
    if len(row_game_ids) != len(rows):
        raise ValueError("replay rows contain duplicate game_id")
    if row_game_ids.intersection(exclusion_game_ids):
        raise ValueError("replay exclusion game identity overlaps an eligible row")
    authoritative_game_ids = set(authoritative_inventory["game_ids"])
    if row_game_ids | exclusion_game_ids != authoritative_game_ids:
        raise ValueError(
            "replay rows and exclusions do not match authoritative game membership"
        )
    invalid_exclusions = {
        item["game_id"]: item["reason"]
        for record in authoritative_inventory["invalid_snapshots"].values()
        for item in record["exclusions"]
    }
    supplied_exclusions = {
        item["game_id"]: item["reason"] for item in exclusions
    }
    for game_id, reason in invalid_exclusions.items():
        if supplied_exclusions.get(game_id) != reason:
            raise ValueError(
                "replay exclusions do not match checksum-bound invalid snapshot membership"
            )
    expected_snapshot_identity = canonical_json_hash({
        "identities": [row["identity"] for row in sorted(rows, key=_cohort_sort_key)]
    })
    if expected_snapshot_identity != manifest["snapshot_identity_sha256"]:
        raise ValueError("replay snapshot identity mismatch")
    expected_index = [
        _replay_row_index_entry(row)
        for row in rows
    ]
    if expected_index != manifest.get("rows"):
        raise ValueError("replay row index mismatch")
    return {"manifest": manifest, "rows": rows}


def _read_replay_publication_files(directory_fd):
    try:
        names = set(os.listdir(directory_fd))
    except OSError as error:
        raise ValueError("replay publication cannot be listed") from error
    expected = {"manifest.json", "rows.jsonl"}
    if names != expected:
        raise ValueError("replay publication members are invalid")
    return {
        name: _read_regular_entry(
            directory_fd, name, f"replay publication {name}"
        )[0]
        for name in sorted(expected)
    }


def _validate_replay_artifact_lineage(value, *, components):
    lineage = _mapping(value, "replay artifact lineage")
    _closed(lineage, frozenset(COMPONENTS), "replay artifact lineage")
    for name in COMPONENTS:
        item = lineage[name]
        if name not in components:
            if item is not None:
                raise ValueError("inactive replay component has artifact lineage")
            continue
        item = _mapping(item, f"replay {name} artifact lineage")
        _closed(
            item,
            frozenset({"sha256", "implementation_revision", "source_sha256"}),
            f"replay {name} artifact lineage",
        )
        _hash(item["sha256"], f"replay {name} artifact sha256")
        _commit_hash(
            item["implementation_revision"],
            f"replay {name} implementation_revision",
        )
        sources = item["source_sha256"]
        if type(sources) is not list or not sources:
            raise ValueError(f"replay {name} source_sha256 is invalid")
        for source in sources:
            _hash(source, f"replay {name} source_sha256")


def _validate_replay_row(row, manifest, *, authoritative_snapshots):
    for field in ("game_id", "game_date", "scheduled_first_pitch"):
        _text(row[field], f"replay row {field}")
    game_date = date.fromisoformat(row["game_date"])
    pitch = _aware_datetime(
        row["scheduled_first_pitch"], "replay scheduled_first_pitch"
    )
    if (
        pitch.date() != game_date
        or not row["game_id"].startswith(game_date.strftime("%Y%m%d") + "-")
    ):
        raise ValueError("replay game identity does not match scheduled date")
    identity = _mapping(row["identity"], "replay row identity")
    _closed(identity, _REPLAY_IDENTITY_FIELDS, "replay row identity")
    expected_identity = {
        "config_sha256": manifest["config_sha256"],
        "fitted_sha256": manifest["fitted_sha256"],
        "game_id": row["game_id"],
        "game_date": row["game_date"],
        "scheduled_first_pitch": row["scheduled_first_pitch"],
        "model_revision": manifest["model_revision"],
        "seed": manifest["seed"],
    }
    for field, expected in expected_identity.items():
        if identity[field] != expected:
            raise ValueError(f"replay row identity {field} mismatch")
    home_team = _text(identity["home_team"], "replay row home_team")
    away_team = _text(identity["away_team"], "replay row away_team")
    if home_team == away_team:
        raise ValueError("replay row team identity is invalid")
    snapshot_sha256 = _hash(
        identity["snapshot_sha256"], "replay row snapshot_sha256"
    )
    authoritative_snapshot = authoritative_snapshots.get(snapshot_sha256)
    if authoritative_snapshot is None:
        raise ValueError(
            "replay row snapshot is absent from the authoritative frozen root"
        )
    if authoritative_snapshot["game_date"] != row["game_date"]:
        raise ValueError("replay row date does not match authoritative snapshot")
    authoritative_game = authoritative_snapshot["games"].get(row["game_id"])
    if authoritative_game is None:
        raise ValueError("replay game is absent from its authoritative snapshot")
    for field, identity_field in (
        ("scheduled_first_pitch", "scheduled_first_pitch"),
        ("home_team", "home_team"),
        ("away_team", "away_team"),
    ):
        expected = authoritative_game.get(field)
        if expected is not None and identity[identity_field] != expected:
            raise ValueError(f"replay row {field} does not match authoritative snapshot")
    authoritative_sources = _validate_authoritative_source_references(
        authoritative_game["references"],
        scheduled_first_pitch=row["scheduled_first_pitch"],
    )
    replay_sources = _mapping(row["provenance"], "replay provenance").get(
        "authoritative_source_references"
    )
    if replay_sources != authoritative_sources:
        raise ValueError(
            "replay row source provenance does not match authoritative snapshot"
        )
    if (
        identity["source_reference_map_sha256"]
        != canonical_json_hash({"references": authoritative_sources})
    ):
        raise ValueError("replay row authoritative source map identity mismatch")
    sources = _hash_list(row["source_sha256"], "replay row source_sha256")
    if sources != _hash_list(identity["source_sha256"], "replay identity source_sha256"):
        raise ValueError("replay row identity source lineage mismatch")
    if sources != sorted({item["source_sha256"] for item in authoritative_sources}):
        raise ValueError("replay row source hashes do not match authoritative references")
    lineage, _hindsight = _validate_feature_lineage(
        row["feature_lineage"],
        scheduled_first_pitch=row["scheduled_first_pitch"],
        authoritative_source_references=authoritative_sources,
    )
    if identity["feature_lineage_sha256"] != lineage["sha256"]:
        raise ValueError("replay row identity feature lineage mismatch")
    artifacts = _mapping(row["artifact_sha256"], "replay row artifact hashes")
    _closed(artifacts, frozenset(COMPONENTS), "replay row artifact hashes")
    for name in COMPONENTS:
        expected_lineage = manifest["artifact_lineage"][name]
        expected_hash = None if expected_lineage is None else expected_lineage["sha256"]
        if artifacts[name] != expected_hash:
            raise ValueError("replay row artifact hash mismatch")
    for field in ("score_array_sha256", "late_draws_sha256", "sha256"):
        _hash(row[field], f"replay row {field}")
    _validate_replay_scores(row["scores"])
    _validate_replay_market_products(
        row["market_products"], home_team=home_team, away_team=away_team
    )
    _validate_replay_handoff(
        row["handoff"], expected_team_ids={home_team, away_team}
    )
    _validate_replay_provenance(
        row["provenance"], manifest,
        scheduled_first_pitch=row["scheduled_first_pitch"],
        authoritative_source_references=authoritative_sources,
    )
    if row["variant"] == "baseline":
        if row["paired_baseline_row_sha256"] is not None:
            raise ValueError("baseline replay row cannot name a paired row")
    else:
        _hash(
            row["paired_baseline_row_sha256"],
            "replay row paired_baseline_row_sha256",
        )


def _validate_feature_lineage(
    value, *, scheduled_first_pitch, authoritative_source_references
):
    lineage = _mapping(value, "replay feature lineage")
    _closed(lineage, _FEATURE_LINEAGE_FIELDS, "replay feature lineage")
    if lineage["schema_version"] != "calibration-feature-lineage.v1":
        raise ValueError("replay feature lineage schema is invalid")
    _verify_checksum(lineage, "replay feature lineage")
    families = _mapping(lineage["families"], "replay feature families")
    _closed(families, frozenset(_FEATURE_FAMILIES), "replay feature families")
    pitch = _aware_datetime(scheduled_first_pitch, "replay scheduled_first_pitch")
    authoritative = {
        item["source_id"]: item
        for item in _validate_authoritative_source_references(
            authoritative_source_references,
            scheduled_first_pitch=scheduled_first_pitch,
        )
    }
    observed_source_ids = set()
    hindsight_fields = []
    for name in _FEATURE_FAMILIES:
        family = _mapping(families[name], f"replay {name} feature family")
        _closed(family, _FEATURE_FAMILY_FIELDS, f"replay {name} feature family")
        material = _mapping(family["material"], f"replay {name} feature material")
        _validate_json_tree(material, f"replay {name} feature material")
        if canonical_json_hash(material) != family["input_sha256"]:
            raise ValueError(f"replay {name} feature material hash mismatch")
        expected_fields = _flatten_leaf_paths(material)
        fields = _text_list(family["fields"], f"replay {name} feature fields")
        if fields != expected_fields:
            raise ValueError(f"replay {name} feature field lineage is incomplete")
        unknown_fields = [
            field for field in fields if not _feature_field_allowed(name, field)
        ]
        if unknown_fields:
            raise ValueError(
                f"replay {name} feature field is outside the authoritative allowlist"
            )
        sources = family["sources"]
        if type(sources) is not list or not sources:
            raise ValueError(f"replay {name} feature sources are incomplete")
        source_ids = set()
        source_kinds = set()
        for raw in sources:
            source = _mapping(raw, f"replay {name} feature source")
            _closed(source, _FEATURE_SOURCE_FIELDS, f"replay {name} feature source")
            source_id = _text(source["source_id"], f"replay {name} source_id")
            if source_id in source_ids:
                raise ValueError(f"replay {name} feature source is duplicate")
            source_ids.add(source_id)
            source_kind = _text(
                source["source_kind"], f"replay {name} source_kind"
            )
            if source_kind in source_kinds:
                raise ValueError(
                    f"replay {name} feature source classification is invalid"
                )
            source_kinds.add(source_kind)
            source_hash = _hash(
                source["source_sha256"], f"replay {name} source_sha256"
            )
            reference = authoritative.get(source_id)
            if reference is None or {
                key: source[key] for key in _SOURCE_REFERENCE_FIELDS
            } != reference:
                raise ValueError(
                    f"replay {name} feature source does not match authoritative provenance"
                )
            observed_source_ids.add(source_id)
            as_of = _aware_datetime(source["as_of"], f"replay {name} source as_of")
            evidence_class = _EVIDENCE_CLASS_BY_SOURCE_KIND.get(source_kind)
            if evidence_class is None:
                raise ValueError(
                    f"replay {name} feature source classification is invalid"
                )
            if source["evidence_class"] != evidence_class:
                raise ValueError("replay feature evidence_class is invalid")
            if evidence_class == "immutable_pregame" and (
                source_kind not in _FEATURE_SOURCE_KINDS[name] or as_of >= pitch
            ):
                raise ValueError("replay feature source must be pregame")
            if evidence_class == "hindsight_only":
                hindsight_fields.extend(
                    f"{name}.{field}[{source_id}]" for field in fields
                )
        required_missing = not _FEATURE_REQUIRED_SOURCE_KINDS[name].issubset(
            source_kinds
        )
        if required_missing and not any(
            _EVIDENCE_CLASS_BY_SOURCE_KIND.get(kind) == "hindsight_only"
            for kind in source_kinds
        ):
            raise ValueError(
                f"replay {name} feature source classification is incomplete"
            )
    if observed_source_ids != set(authoritative):
        raise ValueError("replay feature sources do not cover row provenance")
    return lineage, sorted(set(hindsight_fields))


def validate_pregame_feature_lineage(
    value, *, scheduled_first_pitch, authoritative_source_references
):
    """Validate complete compiler feature lineage without trusting field names."""

    _lineage, hindsight_fields = _validate_feature_lineage(
        value,
        scheduled_first_pitch=scheduled_first_pitch,
        authoritative_source_references=authoritative_source_references,
    )
    return hindsight_fields


def _validate_authoritative_source_references(
    value, *, scheduled_first_pitch
):
    if type(value) is not list or not value:
        raise ValueError("replay authoritative source references are incomplete")
    pitch = _aware_datetime(scheduled_first_pitch, "replay scheduled_first_pitch")
    result = []
    seen = set()
    for raw in value:
        item = _mapping(raw, "replay authoritative source reference")
        _closed(
            item,
            _SOURCE_REFERENCE_FIELDS,
            "replay authoritative source reference",
        )
        source_id = _text(item["source_id"], "replay authoritative source_id")
        if source_id in seen:
            raise ValueError("replay authoritative source reference is duplicate")
        seen.add(source_id)
        source_kind = _text(
            item["source_kind"], "replay authoritative source_kind"
        )
        if source_kind not in _EVIDENCE_CLASS_BY_SOURCE_KIND:
            raise ValueError("replay authoritative source classification is invalid")
        _hash(item["source_sha256"], "replay authoritative source_sha256")
        as_of = _aware_datetime(item["as_of"], "replay authoritative source as_of")
        if (
            _EVIDENCE_CLASS_BY_SOURCE_KIND[source_kind] == "immutable_pregame"
            and as_of >= pitch
        ):
            raise ValueError("replay authoritative source must be pregame")
        result.append(dict(item))
    expected = sorted(result, key=lambda item: item["source_id"])
    if result != expected:
        raise ValueError("replay authoritative source references are not ordered")
    return result


def _validate_json_tree(value, label):
    if isinstance(value, Mapping):
        for key, nested in value.items():
            if type(key) is not str or not key:
                raise ValueError(f"{label} keys must be text")
            _validate_json_tree(nested, label)
    elif isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        for nested in value:
            _validate_json_tree(nested, label)
    elif value is None or type(value) in {str, bool, int}:
        return
    elif type(value) is float and math.isfinite(value):
        return
    else:
        raise ValueError(f"{label} contains an invalid value")


def _flatten_leaf_paths(value, prefix=""):
    result = []
    if isinstance(value, Mapping):
        for key in sorted(value):
            child = f"{prefix}.{key}" if prefix else str(key)
            result.extend(_flatten_leaf_paths(value[key], child))
    elif isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        for index, nested in enumerate(value):
            result.extend(_flatten_leaf_paths(nested, f"{prefix}[{index}]"))
    else:
        result.append(prefix)
    return result


def _feature_field_allowed(family, path):
    side_match = re.fullmatch(r"(home|away)\.(.+)", path)
    if family == "starter" and side_match:
        suffix = side_match.group(2)
        if suffix in _STARTER_FIELDS:
            return True
        collapse = re.fullmatch(r"collapse_paths\.(.+)", suffix)
        return bool(collapse and collapse.group(1) in _COLLAPSE_PATH_FIELDS)
    if family == "offense" and side_match:
        suffix = side_match.group(2)
        if suffix in _OFFENSE_FIELDS:
            return True
        lineage = re.fullmatch(r"full_lineup_expected_runs_lineage\.(.+)", suffix)
        if not lineage:
            return False
        lineage_suffix = lineage.group(1)
        if lineage_suffix in _OFFENSE_LINEAGE_FIELDS:
            return True
        return re.fullmatch(
            r"sources\[(?:0|[1-9][0-9]*)\]\.(?:source_id|sha256)",
            lineage_suffix,
        ) is not None
    if family == "bullpen" and side_match:
        return side_match.group(2) in _BULLPEN_FIELDS
    if family == "handoff" and side_match:
        suffix = side_match.group(2)
        if suffix in _HANDOFF_FIELDS:
            return True
        evidence = re.fullmatch(r"evidence\.(.+)", suffix)
        if not evidence:
            return False
        evidence_suffix = evidence.group(1)
        if evidence_suffix in _HANDOFF_EVIDENCE_FIELDS:
            return True
        if re.fullmatch(
            r"eligible_player_ids\[(?:0|[1-9][0-9]*)\]", evidence_suffix
        ):
            return True
        window = re.fullmatch(
            r"(?:inherited_runner_window|workload_window)\.(.+)",
            evidence_suffix,
        )
        if window:
            return window.group(1) in _HANDOFF_WINDOW_FIELDS
        candidate = re.fullmatch(
            r"candidate_pair\[(0|1)\]\.(.+)", evidence_suffix
        )
        return bool(
            candidate and candidate.group(2) in _HANDOFF_CANDIDATE_FIELDS
        )
    if family == "context":
        return path in _CONTEXT_FIELDS
    if family == "market":
        return _market_feature_field_allowed(path)
    return False


def _market_feature_field_allowed(path):
    if path in _MARKET_THRESHOLD_FIELDS:
        return True
    prefix = "priority_context."
    if not path.startswith(prefix):
        return False
    suffix = path[len(prefix):]
    match = re.fullmatch(r"bullpen_confidence\.(home|away)", suffix)
    if match:
        return True
    match = re.fullmatch(
        r"bullpen_tail_risk\.(home|away)\.(effective_sigma|risk|variance_weight)",
        suffix,
    )
    if match:
        return True
    match = re.fullmatch(r"priority_guardrails\.(.+)", suffix)
    if match:
        return match.group(1) in _PRIORITY_GUARDRAIL_FIELDS
    if re.fullmatch(r"starter_collapse\.(home|away)", suffix):
        return True
    if re.fullmatch(
        r"starter_sample\.(home|away)\."
        r"(exit_history_available|exit_opportunities|outs|pitch_mix_opportunities)",
        suffix,
    ):
        return True
    if re.fullmatch(
        r"starter_survival\.(home|away)\."
        r"(exit_before_5|expected_outs|uncertainty)",
        suffix,
    ):
        return True
    if suffix in {
        "run_conversion_gate.reason", "run_conversion_gate.schema_version",
        "run_conversion_gate.status",
    }:
        return True
    aggregation = re.fullmatch(
        r"run_conversion_gate\.aggregation_policy\.(.+)", suffix
    )
    if aggregation:
        return aggregation.group(1) in _CONVERSION_AGGREGATION_FIELDS
    side = re.fullmatch(r"run_conversion_gate\.(home|away)\.(.+)", suffix)
    if not side:
        return False
    side_suffix = side.group(2)
    if side_suffix in _CONVERSION_SIDE_FIELDS:
        return True
    coverage = re.fullmatch(r"coverage\.(.+)", side_suffix)
    if coverage:
        return coverage.group(1) in _CONVERSION_COVERAGE_FIELDS
    component = re.fullmatch(r"components\.([^.]+)\.(.+)", side_suffix)
    return bool(
        component
        and component.group(1) in _CONVERSION_COMPONENTS
        and component.group(2) in _CONVERSION_COMPONENT_FIELDS
    )


def _validate_replay_scores(value):
    scores = _mapping(value, "replay scores")
    _closed(scores, _SCORE_FIELDS, "replay scores")
    first = _finite_metric(scores["first_five_total_mean"], "first-five total mean")
    full = _finite_metric(scores["full_game_total_mean"], "full-game total mean")
    if first < 0.0 or full < 0.0 or first > full:
        raise ValueError("replay score means are outside the valid range")


def _validate_replay_market_products(value, *, home_team, away_team):
    if type(value) is not list or not value:
        raise ValueError("replay market products must be a non-empty list")
    seen = set()
    allowed = {
        "full_game_side", "full_game_handicap", "first_five_handicap",
        "full_game_total", "first_five_total",
    }
    for raw in value:
        product = _mapping(raw, "replay market product")
        _closed(product, _MARKET_PRODUCT_FIELDS, "replay market product")
        product_id = _text(product["product_id"], "replay product_id")
        if product_id not in allowed or product_id in seen:
            raise ValueError("replay market product identity is invalid or duplicate")
        seen.add(product_id)
        _text(product["selected_event"], "replay selected_event")
        selected = _finite_metric(
            product["selected_probability"], "replay selected_probability"
        )
        if not 0.0 <= selected <= 1.0:
            raise ValueError("replay selected probability is outside [0, 1]")
        probabilities = _mapping(product["probabilities"], "replay probabilities")
        probability_fields = (
            {"home", "away", "tie"}
            if product_id == "full_game_side"
            else {"cover", "no_cover"}
            if "handicap" in product_id
            else {"over", "under", "push"}
        )
        _closed(
            probabilities,
            frozenset(probability_fields),
            "replay probability fields",
        )
        values = [
            _finite_metric(probability, "replay probability")
            for probability in probabilities.values()
        ]
        if any(probability < 0.0 or probability > 1.0 for probability in values):
            raise ValueError("replay probability is outside [0, 1]")
        if abs(sum(values) - 1.0) > 2e-6:
            raise ValueError("replay probabilities do not sum to one")
        selected_fields = (
            ("home", "away")
            if product_id == "full_game_side"
            else ("cover", "no_cover")
            if "handicap" in product_id
            else ("over", "under")
        )
        expected_selected = max(float(probabilities[name]) for name in selected_fields)
        selected_matches = (
            round(selected, 6) == expected_selected
            if "handicap" in product_id
            else math.isclose(
                selected, expected_selected, rel_tol=0.0, abs_tol=1e-12
            )
        )
        if not selected_matches:
            raise ValueError("replay selected probability does not match product")
        if (
            product_id == "full_game_side"
            and product["selected_event"] not in {"home", "away"}
        ) or (
            "total" in product_id
            and product["selected_event"] not in {"over", "under"}
        ) or (
            "handicap" in product_id
            and product["selected_event"] not in {home_team, away_team}
        ):
            raise ValueError("replay selected event does not match product")
        if product_id == "full_game_side" or "total" in product_id:
            event_probability = float(probabilities[product["selected_event"]])
            if not math.isclose(
                selected, event_probability, rel_tol=0.0, abs_tol=1e-12
            ):
                raise ValueError("replay selected event probability is inconsistent")
        line = product["line"]
        if product_id == "full_game_side" and line is not None:
            raise ValueError("replay side product cannot have a line")
        if product_id != "full_game_side" and line is None:
            raise ValueError("replay priced product requires a line")
        if line is not None:
            _finite_metric(line, "replay market line")
        for field in (
            "response_active", "priority_eligible_without_conversion", "retained"
        ):
            if type(product[field]) is not bool:
                raise ValueError(f"replay market {field} must be boolean")


def _validate_replay_handoff(value, *, expected_team_ids):
    if type(value) is not list or len(value) != 2:
        raise ValueError("replay handoff must contain two team traces")
    teams = set()
    for raw in value:
        handoff = _mapping(raw, "replay handoff trace")
        _closed(handoff, _REPLAY_HANDOFF_FIELDS, "replay handoff trace")
        team_id = _text(handoff["team_id"], "replay handoff team_id")
        if team_id in teams:
            raise ValueError("replay handoff team_id is duplicate")
        teams.add(team_id)
        expected_outs = _finite_metric(
            handoff["expected_starter_outs"], "replay expected_starter_outs"
        )
        mean = _finite_metric(handoff["bridge_mean"], "replay bridge_mean")
        q90 = _finite_metric(handoff["bridge_q90"], "replay bridge_q90")
        if not 0.0 <= expected_outs <= 27.0 or mean < 0.0 or q90 < mean:
            raise ValueError("replay handoff values are outside the valid range")
        if (
            type(handoff["bridge_draw_count"]) is not int
            or isinstance(handoff["bridge_draw_count"], bool)
            or handoff["bridge_draw_count"] < 10_000
        ):
            raise ValueError("replay handoff draw count is invalid")
        _hash(handoff["bridge_draws_sha256"], "replay bridge draws sha256")
    if teams != expected_team_ids:
        raise ValueError("replay handoff teams do not match replay identity")


def _validate_replay_provenance(
    value, manifest, *, scheduled_first_pitch, authoritative_source_references
):
    provenance = _mapping(value, "replay provenance")
    _closed(provenance, _REPLAY_PROVENANCE_FIELDS, "replay provenance")
    references = _validate_authoritative_source_references(
        provenance["authoritative_source_references"],
        scheduled_first_pitch=scheduled_first_pitch,
    )
    if references != authoritative_source_references:
        raise ValueError("replay provenance is not authoritative")
    for field in ("compiler_commit", "simulator_commit", "model_revision"):
        if provenance[field] != manifest[field]:
            raise ValueError(f"replay provenance {field} mismatch")
    fitted = _mapping(provenance["fitted_provenance"], "replay fitted provenance")
    _closed(fitted, _FITTED_PROVENANCE_FIELDS, "replay fitted provenance")
    for field in ("feature_schema_hash", "fitted_artifact_hash", "parameter_hash"):
        _hash(fitted[field], f"replay fitted provenance {field}")
    if fitted["fitted_artifact_hash"] != manifest["fitted_sha256"]:
        raise ValueError("replay fitted provenance hash mismatch")
    if fitted["model_version"] != manifest["model_revision"]:
        raise ValueError("replay fitted provenance model mismatch")
    _text(
        fitted["pitcher_only_ratio_bounds_sample_size"],
        "replay pitcher-only ratio sample size",
    )
    _text(
        fitted["pitcher_only_ratio_bounds_status"],
        "replay pitcher-only ratio status",
    )


def _compile_replay_row(
    *, game, compiled, config, fitted_payload, priors, variant, components,
    parsed_artifacts, seed, snapshot_sha256, config_sha256,
    fitted_sha256, compiler_commit, simulator_commit, source_references,
):
    from .live_pipeline import _jsonable
    from .market import run_projection

    baseball = _jsonable(compiled.baseball_input)
    priority = _jsonable(compiled.priority_context)
    feature_lineage = _feature_lineage(
        baseball,
        priority=priority,
        thresholds=_jsonable(compiled.thresholds),
        source_references=source_references,
    )
    authoritative_source_references = _source_reference_map(source_references)
    _activate_replay_components(
        baseball=baseball,
        priority=priority,
        game=game,
        config=config,
        components=components,
        artifacts=parsed_artifacts,
    )
    simulation_config = config.simulation.model_dump(mode="python")
    simulation_config["seed"] = seed
    pregame = {
        "game_id": str(game["game_id"]),
        "model_version": str(priors.model_version),
        "feature_schema_hash": str(priors.feature_schema_hash),
        "config": simulation_config,
        "baseball_input": baseball,
    }
    projection = run_projection(
        pregame,
        fitted_model=fitted_payload,
        thresholds=compiled.thresholds,
        priority_policy=config.market.side_priority.model_dump(mode="python"),
        priority_context=priority,
        include_evaluation_trace=True,
    ).to_dict()
    baseball_projection = projection["baseball_projection"]
    evaluation_trace = baseball_projection.pop("evaluation_trace")
    market_evaluation = projection["market_evaluation"]
    identity = {
        "snapshot_sha256": snapshot_sha256,
        "source_sha256": list(compiled.source_hashes),
        "feature_lineage_sha256": feature_lineage["sha256"],
        "source_reference_map_sha256": canonical_json_hash(
            {"references": authoritative_source_references}
        ),
        "config_sha256": config_sha256,
        "fitted_sha256": fitted_sha256,
        "game_id": str(game["game_id"]),
        "game_date": str(game["game_date"]),
        "scheduled_first_pitch": str(game["scheduled_first_pitch"]),
        "home_team": str(baseball["home_team"]),
        "away_team": str(baseball["away_team"]),
        "model_revision": str(priors.model_version),
        "seed": seed,
    }
    artifact_sha256 = {
        name: (
            getattr(parsed_artifacts[name], "sha256")
            if name in parsed_artifacts
            else None
        )
        for name in COMPONENTS
    }
    row = {
        "schema_version": REPLAY_ROW_SCHEMA,
        "variant": variant,
        "active_components": list(components),
        "game_id": str(game["game_id"]),
        "game_date": str(game["game_date"]),
        "scheduled_first_pitch": str(game["scheduled_first_pitch"]),
        "identity": identity,
        "artifact_sha256": artifact_sha256,
        "source_sha256": list(compiled.source_hashes),
        "feature_lineage": feature_lineage,
        "scores": {
            "first_five_total_mean": baseball_projection["score_summary"]["first_five_total"]["mean"],
            "full_game_total_mean": baseball_projection["score_summary"]["full_game_total"]["mean"],
        },
        "score_array_sha256": _qualified_hash(baseball_projection["draw_hash"]),
        "late_draws_sha256": evaluation_trace["late_draws_sha256"],
        "market_products": _replay_market_products(market_evaluation, priority),
        "handoff": _handoff_predictions(baseball, evaluation_trace),
        "provenance": {
            "compiler_commit": compiler_commit,
            "simulator_commit": simulator_commit,
            "model_revision": str(priors.model_version),
            "fitted_provenance": _json_value(compiled.fitted_provenance, "fitted provenance"),
            "authoritative_source_references": authoritative_source_references,
        },
        "paired_baseline_row_sha256": None,
        "sha256": None,
    }
    row["sha256"] = canonical_json_hash(row, omit_sha256=True)
    return row


def _activate_replay_components(*, baseball, priority, game, config, components, artifacts):
    from .live_input import _starter_entry_band
    from .run_conversion_support import build_run_conversion_gate

    if "first_five" in components:
        artifact = artifacts["first_five"]
        if artifact.calibration_confidence < artifact.minimum_calibration_confidence:
            raise ValueError("first-five replay artifact confidence is insufficient")
        baseball["first_five_calibration"] = {
            "schema_version": "first-five-calibration-runtime.v1",
            "status": "calibrated",
            "artifact_sha256": artifact.sha256,
            "effective_share": {
                "away": artifact.effective_share(
                    str(game["venue_id"]), _starter_entry_band(baseball["home_starter"])
                ),
                "home": artifact.effective_share(
                    str(game["venue_id"]), _starter_entry_band(baseball["away_starter"])
                ),
            },
            "calibration_confidence": artifact.calibration_confidence,
            "bootstrap_standard_error": artifact.bootstrap_standard_error,
            "source_quality_reason": None,
        }
    if "handoff" in components:
        artifact = artifacts["handoff"]
        values = artifact.runtime_values(config.live)
        for side in ("home", "away"):
            cluster = baseball["bullpen"][side]["handoff_cluster"]
            cluster.update(values)
            cluster["status"] = "calibrated"
            cluster["artifact_sha256"] = artifact.sha256
    if "run_conversion" in components:
        artifact = artifacts["run_conversion"]
        gate = priority["run_conversion_gate"]
        priority["run_conversion_gate"] = build_run_conversion_gate(
            {key: gate["home"][key] for key in ("components", "coverage")},
            {key: gate["away"][key] for key in ("components", "coverage")},
            artifact,
        )


def _load_replay_artifacts(paths, config):
    from .first_five_calibration import load_first_five_calibration
    from .handoff_residual import load_handoff_residual
    from .run_conversion_support import load_run_conversion_support

    loaders = {
        "first_five": load_first_five_calibration,
        "handoff": load_handoff_residual,
        "run_conversion": load_run_conversion_support,
    }
    result = {}
    for name, path in paths.items():
        if path is None:
            continue
        snapshot = Path(path).read_bytes()
        raw = _strict_json_object(snapshot, f"{name} artifact")
        try:
            created_at = datetime.fromisoformat(str(raw["created_at"]))
        except (KeyError, ValueError) as error:
            raise ValueError(f"{name} artifact created_at is invalid") from error
        result[name] = loaders[name](
            snapshot,
            scheduled_first_pitch=created_at,
            max_age_days=config.live.calibration_artifact_max_age_days,
        )
    return result


def _validated_replay_artifact_paths(active_artifacts, components):
    if not isinstance(active_artifacts, Mapping) or set(active_artifacts) != set(COMPONENTS):
        raise ValueError("replay artifact mapping must name every component")
    result = {}
    for name in COMPONENTS:
        value = active_artifacts[name]
        if (name in components) != (value is not None):
            raise ValueError("replay artifacts must exactly match the variant component set")
        result[name] = None if value is None else Path(value)
    return result


def _artifact_lineage(artifacts):
    return {
        name: (
            None
            if name not in artifacts
            else {
                "sha256": artifacts[name].sha256,
                "implementation_revision": artifacts[name].implementation_revision,
                "source_sha256": list(artifacts[name].source_sha256),
            }
        )
        for name in COMPONENTS
    }


def _replay_manifest(*, rows, exclusions, variant, components, artifact_lineage, paired_baseline_sha256, common):
    ordered = sorted(rows, key=_cohort_sort_key)
    rows_bytes = b"".join(canonical_json_bytes(row) + b"\n" for row in ordered)
    manifest = {
        "schema_version": REPLAY_SCHEMA,
        "variant": variant,
        "active_components": list(components),
        **common,
        "artifact_lineage": artifact_lineage,
        "paired_baseline_sha256": paired_baseline_sha256,
        "snapshot_identity_sha256": canonical_json_hash({
            "identities": [row["identity"] for row in ordered]
        }),
        "candidate_n": len(ordered) + len(exclusions),
        "eligible_n": len(ordered),
        "excluded_n": len(exclusions),
        "exclusions": list(exclusions),
        "rows": [
            _replay_row_index_entry(row)
            for row in ordered
        ],
        "rows_file_sha256": _hash_bytes(rows_bytes),
        "sha256": None,
    }
    manifest["sha256"] = canonical_json_hash(manifest, omit_sha256=True)
    return manifest


def _replay_row_index_entry(row):
    identity = row["identity"]
    return {
        "game_id": row["game_id"],
        "game_date": identity["game_date"],
        "scheduled_first_pitch": identity["scheduled_first_pitch"],
        "sha256": row["sha256"],
        "home_team": identity["home_team"],
        "away_team": identity["away_team"],
        "product_ids": sorted(
            product["product_id"] for product in row["market_products"]
        ),
        "late_draws_sha256": row["late_draws_sha256"],
        "score_array_sha256": row["score_array_sha256"],
    }


def _write_replay_root(root, manifest, rows, *, frozen_pregame_root):
    ordered = sorted(rows, key=_cohort_sort_key)
    rows_bytes = b"".join(
        canonical_json_bytes(row) + b"\n" for row in ordered
    )
    manifest_bytes = canonical_json_bytes(manifest) + b"\n"
    root, parent_fd = _open_output_parent(root, "replay output parent")
    staging_fd = -1
    staging_name = None
    staging_identity = None
    published = False
    try:
        staging_name, staging_fd, staging_identity = _create_staging_directory(
            parent_fd, root.name
        )
        _write_fsynced_entry(staging_fd, "rows.jsonl", rows_bytes)
        _write_fsynced_entry(staging_fd, "manifest.json", manifest_bytes)
        staged_files = _read_replay_publication_files(staging_fd)
        authoritative_inventory = _load_authoritative_frozen_snapshots(
            Path(frozen_pregame_root)
        )
        _validate_replay_publication_bytes(
            staged_files["manifest.json"],
            staged_files["rows.jsonl"],
            authoritative_inventory=authoritative_inventory,
        )
        os.fsync(staging_fd)

        existing = _entry_metadata(parent_fd, root.name)
        if existing is not None:
            existing_files = _read_replay_directory_at(
                parent_fd, root.name, existing
            )
            if existing_files == staged_files:
                return
            raise FileExistsError(f"replay output root already exists: {root}")

        try:
            _native_noreplace_directory(
                parent_fd, staging_name, root.name
            )
        except FileExistsError as error:
            existing = _entry_metadata(parent_fd, root.name)
            if existing is not None:
                try:
                    existing_files = _read_replay_directory_at(
                        parent_fd, root.name, existing
                    )
                except ValueError:
                    existing_files = None
                if existing_files == staged_files:
                    return
            raise FileExistsError(
                f"replay output root already exists: {root}"
            ) from error
        published = True
        _verify_replay_destination(
            parent_fd,
            root.name,
            staging_identity,
            staged_files,
        )
        os.fsync(parent_fd)
        _verify_pinned_directory_path(
            parent_fd, root.parent, "replay output parent"
        )
        _verify_replay_destination(
            parent_fd,
            root.name,
            staging_identity,
            staged_files,
        )
    finally:
        active_error = sys.exception()
        cleanup_error = None
        if (
            not published
            and staging_fd >= 0
            and staging_name is not None
            and staging_identity is not None
        ):
            try:
                _remove_owned_staging_directory(
                    parent_fd,
                    staging_fd,
                    staging_name,
                    staging_identity,
                )
            except OSError as error:
                cleanup_error = error
        if staging_fd >= 0:
            os.close(staging_fd)
        os.close(parent_fd)
        if cleanup_error is not None:
            if active_error is None:
                raise cleanup_error
            active_error.add_note(f"replay staging cleanup failed: {cleanup_error}")


def _normalized_output_path(path):
    absolute = Path(os.path.abspath(os.fspath(path)))
    parts = absolute.parts
    if (
        sys.platform == "darwin"
        and len(parts) >= 2
        and parts[1] in {"etc", "tmp", "var"}
    ):
        absolute = Path("/private", parts[1]).joinpath(*parts[2:])
    return absolute


def _open_output_parent(path, label):
    output = _normalized_output_path(path)
    if output.name in {"", ".", ".."}:
        raise ValueError(f"{label} must contain a final entry name")
    flags = (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    descriptor = os.open(os.path.sep, flags)
    try:
        for component in output.parent.parts[1:]:
            if component in {"", ".", ".."} or "/" in component:
                raise ValueError(f"{label} contains an unsafe path component")
            try:
                metadata = os.stat(
                    component, dir_fd=descriptor, follow_symlinks=False
                )
            except FileNotFoundError:
                try:
                    os.mkdir(component, 0o755, dir_fd=descriptor)
                except FileExistsError:
                    pass
                metadata = os.stat(
                    component, dir_fd=descriptor, follow_symlinks=False
                )
            if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
                raise ValueError(f"{label} contains a symlink or non-directory")
            child = os.open(component, flags, dir_fd=descriptor)
            opened = os.fstat(child)
            if (opened.st_dev, opened.st_ino) != (
                metadata.st_dev,
                metadata.st_ino,
            ):
                os.close(child)
                raise OSError(f"{label} changed while being opened")
            os.close(descriptor)
            descriptor = child
        _verify_pinned_directory_path(descriptor, output.parent, label)
        return output, descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _verify_pinned_directory_path(descriptor, path, label):
    opened = os.fstat(descriptor)
    try:
        named = os.stat(path, follow_symlinks=False)
    except OSError as error:
        raise OSError(f"{label} changed") from error
    if (
        not stat.S_ISDIR(opened.st_mode)
        or not stat.S_ISDIR(named.st_mode)
        or (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino)
    ):
        raise OSError(f"{label} changed")


def _entry_metadata(directory_fd, name):
    try:
        return os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _read_regular_entry(directory_fd, name, label):
    metadata = _entry_metadata(directory_fd, name)
    if metadata is None:
        raise ValueError(f"{label} is missing")
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
        raise ValueError(f"{label} must be a regular non-symlink file")
    try:
        descriptor = os.open(
            name,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
            dir_fd=directory_fd,
        )
    except OSError as error:
        raise ValueError(f"{label} cannot be opened safely") from error
    try:
        opened = os.fstat(descriptor)
        if (opened.st_dev, opened.st_ino) != (metadata.st_dev, metadata.st_ino):
            raise ValueError(f"{label} changed while being opened")
        chunks = []
        while True:
            chunk = os.read(descriptor, 1024 * 1024)
            if not chunk:
                break
            chunks.append(chunk)
        named = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        if (named.st_dev, named.st_ino) != (opened.st_dev, opened.st_ino):
            raise ValueError(f"{label} changed while being read")
        return b"".join(chunks), (opened.st_dev, opened.st_ino)
    finally:
        os.close(descriptor)


def _open_directory_entry(parent_fd, name, metadata, label):
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
        raise ValueError(f"{label} must be a regular non-symlink directory")
    try:
        descriptor = os.open(
            name,
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_NOFOLLOW", 0),
            dir_fd=parent_fd,
        )
    except OSError as error:
        raise ValueError(f"{label} cannot be opened safely") from error
    opened = os.fstat(descriptor)
    if (opened.st_dev, opened.st_ino) != (metadata.st_dev, metadata.st_ino):
        os.close(descriptor)
        raise ValueError(f"{label} changed while being opened")
    return descriptor


def _read_replay_directory_at(parent_fd, name, metadata):
    descriptor = _open_directory_entry(
        parent_fd, name, metadata, "existing replay publication"
    )
    try:
        return _read_replay_publication_files(descriptor)
    finally:
        os.close(descriptor)


def _create_staging_directory(parent_fd, destination_name):
    for _attempt in range(32):
        name = f".{destination_name}.{secrets.token_hex(16)}.staging"
        try:
            os.mkdir(name, 0o700, dir_fd=parent_fd)
        except FileExistsError:
            continue
        metadata = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        descriptor = _open_directory_entry(
            parent_fd, name, metadata, "replay staging directory"
        )
        return name, descriptor, (metadata.st_dev, metadata.st_ino)
    raise FileExistsError("cannot allocate private replay staging directory")


def _write_fsynced_entry(directory_fd, name, payload):
    descriptor = os.open(
        name,
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0),
        0o600,
        dir_fd=directory_fd,
    )
    try:
        view = memoryview(payload)
        while view:
            written = os.write(descriptor, view)
            if written <= 0:
                raise OSError("short replay publication write")
            view = view[written:]
        os.fchmod(descriptor, 0o644)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _native_noreplace_directory(parent_fd, source_name, destination_name):
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        try:
            rename = libc.renameatx_np
        except AttributeError as error:
            raise OSError(
                errno.ENOTSUP, "atomic no-replace directory rename is unsupported"
            ) from error
        flag = _RENAME_EXCL
    elif sys.platform.startswith("linux"):
        try:
            rename = libc.renameat2
        except AttributeError as error:
            raise OSError(
                errno.ENOTSUP, "atomic no-replace directory rename is unsupported"
            ) from error
        flag = _RENAME_NOREPLACE
    else:
        raise OSError(
            errno.ENOTSUP, "atomic no-replace directory rename is unsupported"
        )
    rename.argtypes = (
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    )
    rename.restype = ctypes.c_int
    ctypes.set_errno(0)
    result = rename(
        parent_fd,
        os.fsencode(source_name),
        parent_fd,
        os.fsencode(destination_name),
        flag,
    )
    if result == 0:
        return
    error_number = ctypes.get_errno()
    if error_number in {errno.EEXIST, errno.ENOTEMPTY}:
        raise FileExistsError(
            error_number,
            f"replay output root already exists: {destination_name}",
        )
    raise OSError(
        error_number,
        os.strerror(error_number),
        os.fspath(destination_name),
    )


def _verify_replay_destination(
    parent_fd, name, expected_identity, expected_files
):
    metadata = _entry_metadata(parent_fd, name)
    if metadata is None or (metadata.st_dev, metadata.st_ino) != expected_identity:
        raise OSError("published replay root changed")
    if _read_replay_directory_at(parent_fd, name, metadata) != expected_files:
        raise OSError("published replay root content changed")


def _remove_owned_staging_directory(
    parent_fd, staging_fd, staging_name, staging_identity
):
    metadata = _entry_metadata(parent_fd, staging_name)
    if metadata is None:
        return
    if (metadata.st_dev, metadata.st_ino) != staging_identity:
        raise OSError("replay staging directory was replaced")
    opened = os.fstat(staging_fd)
    if (opened.st_dev, opened.st_ino) != staging_identity:
        raise OSError("replay staging descriptor changed")
    for name in os.listdir(staging_fd):
        member = os.stat(name, dir_fd=staging_fd, follow_symlinks=False)
        if not stat.S_ISREG(member.st_mode):
            raise OSError("replay staging directory contains an unexpected entry")
        os.unlink(name, dir_fd=staging_fd)
    os.rmdir(staging_name, dir_fd=parent_fd)


def _load_authoritative_frozen_snapshots(frozen_pregame_root):
    from .live_sources import load_live_source_manifest_bytes

    pregame_root = Path(frozen_pregame_root)
    repository_root = _replay_repository_root(pregame_root)
    snapshots = {}
    invalid_snapshots = {}
    ordered_snapshots = []
    all_games = {}
    manifests = sorted(
        path
        for path in pregame_root.glob("*/final/v2-input/manifest.json")
        if path.parent.parent.name == "final"
    )
    for manifest_path in manifests:
        manifest_bytes = manifest_path.read_bytes()
        snapshot_sha256 = _hash_bytes(manifest_bytes)
        if snapshot_sha256 in snapshots or snapshot_sha256 in invalid_snapshots:
            raise ValueError("authoritative frozen snapshot identity is duplicate")
        source_roots = (repository_root, manifest_path.parent)
        games = _checksum_bound_snapshot_games(manifest_bytes, source_roots)
        try:
            bundle = _load_replay_source_bundle(
                manifest_bytes,
                source_roots=source_roots,
                loader=load_live_source_manifest_bytes,
            )
        except (OSError, TypeError, ValueError) as error:
            exclusions = [
                {
                    "game_id": game_id,
                    "reason": f"snapshot_manifest_invalid:{type(error).__name__}",
                }
                for game_id in sorted(games)
            ]
            record = {
                "status": "invalid",
                "snapshot_sha256": snapshot_sha256,
                "game_date": _snapshot_manifest_game_date(manifest_bytes),
                "games": games,
                "exclusions": exclusions,
            }
            invalid_snapshots[snapshot_sha256] = record
        else:
            for game in games.values():
                source_ids = (
                    bundle.manifest.final_snapshot_source_id,
                    *game["referenced_source_ids"],
                )
                if len(set(source_ids)) != len(source_ids) or any(
                    source_id not in bundle.references for source_id in source_ids
                ):
                    raise ValueError(
                        "authoritative frozen game source membership is invalid"
                    )
                game["references"] = _source_reference_map({
                    source_id: bundle.references[source_id]
                    for source_id in source_ids
                })
            record = {
                "status": "valid",
                "snapshot_sha256": snapshot_sha256,
                "game_date": bundle.manifest.game_date.isoformat(),
                "generated_at": bundle.manifest.generated_at.isoformat(),
                "references": _source_reference_map(bundle.references),
                "games": games,
                "bundle": bundle,
            }
            snapshots[snapshot_sha256] = record
        for game_id, game in games.items():
            if game_id in all_games:
                raise ValueError("authoritative frozen game identity is duplicate")
            all_games[game_id] = {
                **game,
                "snapshot_sha256": snapshot_sha256,
                "snapshot_status": record["status"],
            }
        ordered_snapshots.append(record)
    return {
        "snapshots": snapshots,
        "invalid_snapshots": invalid_snapshots,
        "ordered_snapshots": ordered_snapshots,
        "games": all_games,
        "game_ids": sorted(all_games),
    }


def _snapshot_manifest_game_date(manifest_bytes):
    manifest = _strict_json_object(manifest_bytes, "replay source manifest")
    value = _text(manifest.get("game_date"), "replay source game_date")
    date.fromisoformat(value)
    return value


def _replay_repository_root(frozen_pregame_root):
    try:
        pregame_root = Path(frozen_pregame_root).resolve(strict=True)
    except OSError as error:
        raise ValueError("frozen pregame root cannot be resolved") from error
    if not pregame_root.is_dir():
        raise ValueError("frozen pregame root must be a directory")
    if pregame_root.name != "pregame" or pregame_root.parent.name != "data":
        raise ValueError("frozen pregame root must be <repository>/data/pregame")
    return pregame_root.parents[1]


def _load_replay_source_bundle(manifest_bytes, *, source_roots, loader):
    bundles = []
    errors = []
    for root in _distinct_source_roots(source_roots):
        try:
            bundles.append(loader(manifest_bytes, root))
        except (OSError, TypeError, ValueError) as error:
            errors.append(error)
    if len(bundles) == 1:
        return bundles[0]
    if len(bundles) > 1:
        raise ValueError("replay source manifest root is ambiguous")
    raise ValueError("replay source manifest has no valid immutable root") from errors[0]


def _distinct_source_roots(source_roots):
    roots = []
    for raw in source_roots:
        try:
            root = Path(raw).resolve(strict=True)
        except OSError as error:
            raise ValueError("replay source root cannot be resolved") from error
        if not root.is_dir():
            raise ValueError("replay source root must be a directory")
        if root not in roots:
            roots.append(root)
    if not roots:
        raise ValueError("replay source roots are required")
    return roots


def _snapshot_failure_exclusions(manifest_bytes, source_roots, *, reason):
    games = _checksum_bound_snapshot_games(manifest_bytes, source_roots)
    return [
        {"game_id": game_id, "reason": reason}
        for game_id in sorted(games)
    ]


def _checksum_bound_snapshot_games(manifest_bytes, source_roots):
    manifest = _strict_json_object(manifest_bytes, "replay source manifest")
    sources = manifest.get("sources")
    if type(sources) is not list:
        raise ValueError("failed replay snapshot has no authoritative game membership")
    final_sources = [
        source for source in sources
        if isinstance(source, Mapping) and source.get("kind") == "final_snapshot"
    ]
    if len(final_sources) != 1:
        raise ValueError("failed replay snapshot has ambiguous game membership")
    source = final_sources[0]
    relative = source.get("path")
    if (
        type(relative) is not str
        or not relative
        or Path(relative).is_absolute()
        or ".." in Path(relative).parts
    ):
        raise ValueError("failed replay snapshot final path is invalid")
    matching_sources = []
    checksum_mismatches = 0
    for root in _distinct_source_roots(source_roots):
        try:
            path = (root / relative).resolve(strict=True)
        except OSError:
            continue
        if not path.is_relative_to(root) or not path.is_file():
            continue
        source_bytes = path.read_bytes()
        if _hash_bytes(source_bytes) != source.get("sha256"):
            checksum_mismatches += 1
            continue
        if all(path != item[0] for item in matching_sources):
            matching_sources.append((path, source_bytes))
    if len(matching_sources) > 1:
        raise ValueError("failed replay snapshot final source is ambiguous")
    if not matching_sources:
        if checksum_mismatches:
            raise ValueError("failed replay snapshot final source checksum mismatch")
        raise ValueError("failed replay snapshot final source is unavailable")
    snapshot = matching_sources[0][1]
    final = _strict_json_object(snapshot, "failed replay final snapshot")
    games = final.get("games")
    if type(games) is not list:
        raise ValueError("failed replay snapshot game membership is unavailable")
    result = {}
    manifest_date = manifest.get("game_date")
    for game in games:
        if not isinstance(game, Mapping):
            raise ValueError("failed replay snapshot game membership is invalid")
        game_id = game.get("game_id")
        if type(game_id) is not str or not game_id or game_id in result:
            raise ValueError("failed replay snapshot game identity is invalid")
        game_date = game.get("game_date", manifest_date)
        if game_date is not None:
            if type(game_date) is not str:
                raise ValueError("failed replay snapshot game date is invalid")
            try:
                date.fromisoformat(game_date)
            except ValueError as error:
                raise ValueError("failed replay snapshot game date is invalid") from error
        scheduled = game.get("scheduled_first_pitch")
        if scheduled is not None:
            _aware_datetime(scheduled, "failed replay scheduled_first_pitch")
        home = game.get("home_team_id", game.get("home_team"))
        away = game.get("away_team_id", game.get("away_team"))
        if home is not None:
            _text(home, "failed replay home team")
        if away is not None:
            _text(away, "failed replay away team")
        if home is not None and home == away:
            raise ValueError("failed replay snapshot team identity is invalid")
        result[game_id] = {
            "game_id": game_id,
            "game_date": game_date,
            "scheduled_first_pitch": scheduled,
            "home_team": home,
            "away_team": away,
            "referenced_source_ids": _snapshot_referenced_source_ids(game),
        }
    return result


def _snapshot_referenced_source_ids(game):
    value = game.get("referenced_source_ids", ())
    if type(value) not in {list, tuple} or any(
        type(source_id) is not str or not source_id for source_id in value
    ):
        raise ValueError("failed replay snapshot source membership is invalid")
    if len(set(value)) != len(value):
        raise ValueError("failed replay snapshot source membership is duplicate")
    return list(value)


def _replay_market_products(market, priority):
    products = market.get("products", {})
    rows = []
    for name in sorted(products):
        product = products[name]
        if not isinstance(product, Mapping) or product.get("available") is not True:
            continue
        selected_event, probability = _selected_market_event(name, product)
        line = (
            product["displayed_selection"]["line"]
            if "handicap" in name
            else product.get("line")
        )
        rows.append({
            "product_id": name,
            "selected_event": selected_event,
            "selected_probability": probability,
            "probabilities": _json_value(
                product.get("probabilities", {}),
                f"{name} probabilities",
            ),
            "line": line,
            "response_active": _product_response_active(
                name, selected_event, priority, products
            ),
            "priority_eligible_without_conversion": _priority_eligible_without_conversion(
                name, product, market.get("priority_blocks", ())
            ),
            "retained": not _has_conversion_block(
                name, product, market.get("priority_blocks", ())
            ),
        })
    return rows


def _selected_market_event(name, product):
    if name == "full_game_side":
        probabilities = product["probabilities"]
        side = max(("home", "away"), key=lambda key: probabilities[key])
        return side, probabilities[side]
    if "handicap" in name:
        displayed = product["displayed_selection"]
        return str(displayed["team_id"]), displayed["selection_probability"]
    probabilities = product["probabilities"]
    direction = max(("over", "under"), key=lambda key: probabilities[key])
    return direction, probabilities[direction]


def _product_response_active(name, selected_event, priority, products):
    gate = priority.get("run_conversion_gate", {})
    sides = {side: gate.get(side, {}) for side in ("home", "away")}
    if "total" in name:
        return selected_event == "over" and any(
            row.get("response_active") is True for row in sides.values()
        )
    if name == "full_game_side" and selected_event in sides:
        return sides[selected_event].get("response_active") is True
    if "handicap" in name:
        side_product = products.get("full_game_side", {})
        for side in ("home", "away"):
            if selected_event == side_product.get(f"{side}_team"):
                return sides[side].get("response_active") is True
    return False


def _priority_eligible_without_conversion(name, product, blocks):
    conversion_reasons = {
        "run_conversion_gate_failed",
        "run_conversion_support_artifact_unavailable",
    }
    return not any(
        _block_matches_product(block, name, product)
        for block in blocks
        if isinstance(block, Mapping)
        and block.get("reason") not in conversion_reasons
    )


def _has_conversion_block(name, product, blocks):
    return any(
        _block_matches_product(block, name, product)
        and block.get("reason") in {
            "run_conversion_gate_failed",
            "run_conversion_support_artifact_unavailable",
        }
        for block in blocks
        if isinstance(block, Mapping)
    )


def _block_matches_product(block, name, product):
    if name == "full_game_side":
        return block.get("kind") == "side" and block.get("segment", "full_game") == "full_game"
    if name == "full_game_handicap":
        return block.get("kind") == "handicap" and block.get("segment", "full_game") == "full_game"
    if name == "first_five_handicap":
        return block.get("kind") == "handicap" and block.get("segment") == "first_five"
    if name == "full_game_total":
        return block.get("kind") == "total" and block.get("segment", "full_game") == "full_game"
    if name == "first_five_total":
        return block.get("kind") == "total" and block.get("segment") == "first_five"
    return False


def _handoff_predictions(baseball, evaluation_trace):
    bridge_trace = _mapping(
        evaluation_trace.get("bridge"), "simulation evaluation bridge trace"
    )
    rows = []
    for side in ("home", "away"):
        starter = baseball[f"{side}_starter"]
        trace = _mapping(bridge_trace.get(side), f"{side} bridge trace")
        rows.append({
            "team_id": str(baseball[f"{side}_team"]),
            "expected_starter_outs": float(starter["expected_outs"]),
            "bridge_mean": trace["mean"],
            "bridge_q90": trace["q90"],
            "bridge_draw_count": trace["draw_count"],
            "bridge_draws_sha256": trace["draws_sha256"],
        })
    return rows


def _feature_lineage(baseball, *, priority, thresholds, source_references):
    bullpen = _mapping(baseball.get("bullpen"), "replay bullpen inputs")
    bullpen_material = {}
    handoff_material = {}
    for side in ("home", "away"):
        side_bullpen = _mapping(bullpen.get(side), f"replay {side} bullpen")
        bullpen_material[side] = {
            key: deepcopy(value)
            for key, value in side_bullpen.items()
            if key != "handoff_cluster"
        }
        handoff_material[side] = deepcopy(side_bullpen.get("handoff_cluster"))
    materials = {
        "starter": {
            side: deepcopy(baseball[f"{side}_starter"])
            for side in ("home", "away")
        },
        "offense": {
            side: deepcopy(baseball[f"{side}_offense"])
            for side in ("home", "away")
        },
        "bullpen": bullpen_material,
        "handoff": handoff_material,
        "context": deepcopy(_mapping(baseball.get("context"), "replay context")),
        "market": {
            "thresholds": deepcopy(thresholds),
            "priority_context": deepcopy(priority),
        },
    }
    kinds = {
        "starter": {"final_snapshot", "baseball_evidence"},
        "offense": {"final_snapshot", "baseball_evidence", "visual_response"},
        "bullpen": {"baseball_evidence"},
        "handoff": {"baseball_evidence"},
        "context": {"game_context"},
        "market": {"market_thresholds"},
    }
    references = _source_reference_map(source_references)
    families = {}
    for name in _FEATURE_FAMILIES:
        material = _json_value(materials[name], f"replay {name} feature material")
        sources = [
            {
                "source_id": source["source_id"],
                "source_kind": source["source_kind"],
                "source_sha256": source["source_sha256"],
                "as_of": source["as_of"],
                "evidence_class": "immutable_pregame",
            }
            for source in sorted(references, key=lambda item: item["source_id"])
            if source["source_kind"] in kinds[name]
        ]
        if not sources:
            raise ValueError(f"replay {name} feature lineage has no source")
        families[name] = {
            "material": material,
            "input_sha256": canonical_json_hash(material),
            "fields": _flatten_leaf_paths(material),
            "sources": sources,
        }
    lineage = {
        "schema_version": "calibration-feature-lineage.v1",
        "families": families,
        "sha256": None,
    }
    lineage["sha256"] = canonical_json_hash(lineage, omit_sha256=True)
    return lineage


def _source_reference_map(source_references):
    references = []
    for source_id, reference in source_references.items():
        kind = getattr(reference, "kind", None)
        kind = getattr(kind, "value", kind)
        captured_at = getattr(reference, "captured_at", None)
        references.append({
            "source_id": str(source_id),
            "source_kind": str(kind),
            "source_sha256": str(getattr(reference, "sha256")),
            "as_of": (
                captured_at.isoformat()
                if isinstance(captured_at, datetime)
                else str(captured_at)
            ),
        })
    return sorted(references, key=lambda item: item["source_id"])


def _compiled_source_references(bundle, game, source_hashes):
    expected_hashes = set(source_hashes)
    referenced = game.get("referenced_source_ids", ())
    if type(referenced) not in {list, tuple}:
        raise ValueError("compiled replay source IDs are invalid")
    source_ids = (bundle.manifest.final_snapshot_source_id, *referenced)
    if len(set(source_ids)) != len(source_ids):
        raise ValueError("compiled replay source IDs are duplicate")
    result = {
        source_id: bundle.references[source_id]
        for source_id in source_ids
        if source_id in bundle.references
    }
    if set(result) != set(source_ids) or {
        str(getattr(reference, "sha256", "")) for reference in result.values()
    } != expected_hashes:
        raise ValueError("compiled replay source lineage is incomplete")
    return result


def _path_revision(path):
    root = Path(__file__).resolve().parents[2]
    revision = subprocess.run(
        ["git", "log", "-1", "--format=%H", "--", str(path.relative_to(root))],
        cwd=root, text=True, capture_output=True, check=True,
    ).stdout.strip()
    if not _COMMIT.fullmatch(revision):
        raise ValueError("cannot determine replay implementation revision")
    return revision


def _replay_compiler_revision():
    return _path_revision(Path(__file__).with_name("live_pipeline.py"))


def _revision_timestamp(revision):
    root = Path(__file__).resolve().parents[2]
    value = subprocess.run(
        ["git", "show", "-s", "--format=%cI", revision],
        cwd=root, text=True, capture_output=True, check=True,
    ).stdout.strip()
    return _aware_datetime(value, "revision timestamp").isoformat()


def _strict_json_object(snapshot, label):
    try:
        value = json.loads(snapshot, object_pairs_hook=_strict_object, parse_constant=_reject_constant)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"{label} is malformed") from error
    if type(value) is not dict:
        raise ValueError(f"{label} must contain an object")
    return value


def _hash_bytes(value):
    return "sha256:" + hashlib.sha256(value).hexdigest()


def _qualified_hash(value):
    text = str(value)
    return text if text.startswith("sha256:") else f"sha256:{text}"


def validate_acceptance_manifest(
    snapshot: Mapping[str, Any] | bytes,
    *,
    expected: Mapping[str, Any],
    scheduled_first_pitch: datetime | str | None = None,
    max_age_days: int | None = None,
) -> dict[str, Any]:
    """Validate one immutable acceptance manifest against current inputs."""

    manifest = _snapshot(snapshot, "acceptance manifest")
    _closed(manifest, _EVALUATION_ACCEPTANCE_FIELDS, "acceptance manifest")
    if manifest["schema_version"] != ACCEPTANCE_SCHEMA:
        raise ValueError("acceptance schema_version is invalid")
    _verify_checksum(manifest, "acceptance manifest")
    created_at = _aware_datetime(manifest["created_at"], "acceptance created_at")
    _validate_age(
        created_at,
        scheduled_first_pitch=scheduled_first_pitch,
        max_age_days=max_age_days,
        label="acceptance manifest",
    )
    expected_value = validate_expected_lineage_shape(expected)
    official_results = _hash_list_allow_empty(
        manifest["official_result_sha256"],
        "acceptance official_result_sha256",
    )
    if official_results != expected_value["official_result_sha256"]:
        raise ValueError(
            "acceptance official_result_sha256 does not match evaluation inputs"
        )
    for field in (
        "config_sha256",
        "baseline_sha256",
        "cohort_sha256",
        "compiler_commit",
        "simulator_commit",
        "model_revision",
        "evaluator_schema_version",
        "implementation_revision",
    ):
        actual = manifest[field]
        if field.endswith("_sha256"):
            _hash(actual, field)
        elif field.endswith("_commit") or field == "implementation_revision":
            _commit_hash(actual, field)
        else:
            _text(actual, field)
        if actual != expected_value[field]:
            raise ValueError(f"acceptance {field} does not match current inputs")

    decisions = _mapping(manifest["decisions"], "acceptance decisions")
    _closed(decisions, frozenset(DECISIONS), "acceptance decisions")
    normalized = {}
    for name in DECISIONS:
        decision = _mapping(decisions[name], f"acceptance {name} decision")
        _closed(decision, _DECISION_FIELDS, f"acceptance {name} decision")
        status = decision["status"]
        if type(status) is not str or status not in DECISION_STATUSES:
            raise ValueError(f"acceptance {name} status is invalid")
        artifact_hash = _optional_hash(
            decision["artifact_sha256"], f"acceptance {name} artifact_sha256"
        )
        metrics_hash = _optional_hash(
            decision["metrics_sha256"], f"acceptance {name} metrics_sha256"
        )
        if name in COMPONENTS:
            expected_artifact = expected_value["artifact_sha256"][name]
            if artifact_hash != expected_artifact:
                raise ValueError(
                    f"acceptance {name} artifact_sha256 does not match current inputs"
                )
        if status == "passed" and (artifact_hash is None or metrics_hash is None):
            raise ValueError(
                f"acceptance {name} passing decision requires artifact and metrics hashes"
            )
        normalized[name] = {
            "status": status,
            "artifact_sha256": artifact_hash,
            "metrics_sha256": metrics_hash,
        }
    _validate_acceptance_evaluation(
        manifest["evaluation"],
        manifest=manifest,
        decisions=normalized,
        official_results=official_results,
    )
    return {**manifest, "decisions": normalized}


def _validate_acceptance_evaluation(
    value, *, manifest, decisions, official_results
):
    evaluation = _mapping(value, "acceptance evaluation")
    _closed(evaluation, _EVALUATION_FIELDS, "acceptance evaluation")
    _commit_hash(
        evaluation["implementation_revision"],
        "acceptance evaluation implementation_revision",
    )
    if evaluation["implementation_revision"] != manifest["implementation_revision"]:
        raise ValueError("acceptance implementation_revision is inconsistent")
    bootstrap = _mapping(
        evaluation["bootstrap"], "acceptance evaluation bootstrap"
    )
    _closed(bootstrap, _BOOTSTRAP_FIELDS, "acceptance evaluation bootstrap")
    if (
        type(bootstrap["seed"]) is not int
        or isinstance(bootstrap["seed"], bool)
        or bootstrap["resamples"] != 2000
        or bootstrap["confidence_level"] != 0.95
        or bootstrap["interval"] != "two_sided_percentile"
        or bootstrap["resampling_unit"] != "game"
    ):
        raise ValueError("acceptance evaluation bootstrap contract is invalid")
    windows = _mapping(
        evaluation["date_windows"], "acceptance evaluation date windows"
    )
    _closed(
        windows,
        frozenset({"initial_validation", "frozen_replay"}),
        "acceptance evaluation date windows",
    )
    for name in ("initial_validation", "frozen_replay"):
        window = _mapping(windows[name], f"acceptance {name} date window")
        _closed(window, _DATE_WINDOW_FIELDS, f"acceptance {name} date window")
        start = date.fromisoformat(_text(window["start"], f"{name} start"))
        end = date.fromisoformat(_text(window["end"], f"{name} end"))
        if (start, end) != _ACCEPTANCE_PHASE_WINDOWS[name]:
            raise ValueError(f"acceptance {name} date window is invalid")

    official_game_dates = _validate_official_result_lineage(
        evaluation["official_result_lineage"], official_results
    )
    roots = _mapping(evaluation["replay_roots"], "acceptance replay roots")
    _closed(roots, frozenset({"baseline", *DECISIONS}), "acceptance replay roots")
    baseline = _validate_replay_root_lineage(
        roots["baseline"], expected_variant="baseline"
    )
    if baseline["sha256"] != manifest["baseline_sha256"]:
        raise ValueError("acceptance baseline_sha256 does not match replay lineage")
    for field in (
        "config_sha256", "compiler_commit", "simulator_commit", "model_revision"
    ):
        if baseline[field] != manifest[field]:
            raise ValueError(f"acceptance replay baseline {field} mismatch")

    metrics = _mapping(evaluation["metrics"], "acceptance evaluation metrics")
    cohorts = _mapping(evaluation["cohorts"], "acceptance evaluation cohorts")
    _closed(metrics, frozenset(DECISIONS), "acceptance evaluation metrics")
    _closed(cohorts, frozenset(DECISIONS), "acceptance evaluation cohorts")
    if canonical_json_hash(cohorts) != manifest["cohort_sha256"]:
        raise ValueError("acceptance cohort_sha256 mismatch")

    for name in DECISIONS:
        root = roots[name]
        if root is not None:
            expected_variant = {
                "first_five": "first-five",
                "handoff": "handoff",
                "run_conversion": "run-conversion",
                "combined": "combined",
            }[name]
            root = _validate_replay_root_lineage(
                root, expected_variant=expected_variant
            )
            for field in (
                "config_sha256", "fitted_sha256", "compiler_commit",
                "simulator_commit", "model_revision", "seed",
            ):
                if root[field] != baseline[field]:
                    raise ValueError(f"acceptance {name} replay {field} mismatch")
        report = _validate_acceptance_component_report(
            name,
            metrics[name],
            root=root,
            baseline_root=baseline,
            cohorts=cohorts[name],
            bootstrap=bootstrap,
            official_game_dates=official_game_dates,
        )
        if name == "combined" and root is not None:
            expected_statuses = {
                component: decisions[component]["status"]
                for component in COMPONENTS
            }
            if report["independent_component_statuses"] != expected_statuses:
                raise ValueError("acceptance combined independent statuses mismatch")
        if report["status"] != decisions[name]["status"]:
            raise ValueError(f"acceptance {name} metric status mismatch")
        if canonical_json_hash(report) != decisions[name]["metrics_sha256"]:
            raise ValueError(f"acceptance {name} metrics_sha256 mismatch")
        expected_artifact = None
        if root is not None:
            expected_artifact = (
                root["sha256"]
                if name == "combined"
                else root["artifact_lineage"][name]["sha256"]
            )
        if decisions[name]["artifact_sha256"] != expected_artifact:
            raise ValueError(f"acceptance {name} decision artifact lineage mismatch")

    lifecycle = _mapping(evaluation["lifecycle"], "acceptance lifecycle")
    _closed(lifecycle, frozenset(COMPONENTS), "acceptance lifecycle")
    for name in COMPONENTS:
        expected_state = (
            "replay_accepted"
            if decisions[name]["status"] == "passed"
            else "legacy_uncalibrated"
        )
        if lifecycle[name] != expected_state:
            raise ValueError(f"acceptance {name} lifecycle is inconsistent")
    if evaluation["combined_replay_decision"] != decisions["combined"]["status"]:
        raise ValueError("acceptance combined replay decision is inconsistent")


def _validate_official_result_lineage(value, expected_hashes):
    lineage = _mapping(value, "acceptance official result lineage")
    _closed(
        lineage,
        _OFFICIAL_RESULT_LINEAGE_FIELDS,
        "acceptance official result lineage",
    )
    hashes = _hash_list_allow_empty(
        lineage["publication_sha256"],
        "acceptance official publication_sha256",
    )
    if hashes != expected_hashes:
        raise ValueError("acceptance official result lineage mismatch")
    publications = lineage["publications"]
    if type(publications) is not list:
        raise ValueError("acceptance official publications must be a list")
    seen_dates = set()
    seen_games = {}
    publication_hashes = []
    publication_hash_by_date = {}
    expected_excluded_games_by_date = {}
    for raw in publications:
        item = _mapping(raw, "acceptance official publication")
        _closed(
            item,
            _OFFICIAL_PUBLICATION_FIELDS,
            "acceptance official publication",
        )
        game_date = _text(item["game_date"], "official publication game_date")
        date.fromisoformat(game_date)
        if game_date in seen_dates:
            raise ValueError("acceptance official publication date is duplicate")
        seen_dates.add(game_date)
        publication_hashes.append(
            _hash(item["publication_sha256"], "official publication sha256")
        )
        publication_hash_by_date[game_date] = item["publication_sha256"]
        _hash(
            item["checksum_manifest_sha256"],
            "official checksum manifest sha256",
        )
        game_ids = item["game_ids"]
        if type(game_ids) is not list or any(
            type(game_id) is not str or not game_id for game_id in game_ids
        ):
            raise ValueError("acceptance official publication game_ids are invalid")
        if len(set(game_ids)) != len(game_ids) or set(seen_games).intersection(game_ids):
            raise ValueError("acceptance official publication game_id is duplicate")
        seen_games.update({game_id: game_date for game_id in game_ids})
        excluded_game_ids = _text_list(
            item["excluded_game_ids"], "official publication excluded_game_ids"
        )
        if (
            excluded_game_ids != sorted(set(excluded_game_ids))
            or set(game_ids).intersection(excluded_game_ids)
            or set(seen_games).intersection(excluded_game_ids)
        ):
            raise ValueError("acceptance official excluded game identity is invalid")
        expected_excluded_games_by_date[game_date] = frozenset(excluded_game_ids)
    excluded = lineage["excluded_publications"]
    if type(excluded) is not list:
        raise ValueError("acceptance excluded official publications must be a list")
    excluded_dates = set()
    excluded_publication_games = set()
    for raw in excluded:
        item = _mapping(raw, "acceptance excluded official publication")
        _closed(
            item,
            _OFFICIAL_EXCLUDED_PUBLICATION_FIELDS,
            "acceptance excluded official publication",
        )
        game_date = _text(item["game_date"], "excluded official game_date")
        date.fromisoformat(game_date)
        if game_date in seen_dates or game_date in excluded_dates:
            raise ValueError("acceptance excluded official date is duplicate")
        excluded_dates.add(game_date)
        publication_hash = _hash(
            item["publication_sha256"], "excluded official publication sha256"
        )
        publication_hashes.append(publication_hash)
        _hash(
            item["checksum_manifest_sha256"],
            "excluded official checksum manifest sha256",
        )
        game_ids = _text_list(
            item["game_ids"], "excluded official publication game_ids"
        )
        if item["excluded_game_ids"] != []:
            raise ValueError("excluded publication cannot contain game exclusions")
        if (
            game_ids != sorted(set(game_ids))
            or set(seen_games).intersection(game_ids)
            or excluded_publication_games.intersection(game_ids)
        ):
            raise ValueError("acceptance excluded official game_id is duplicate")
        excluded_publication_games.update(game_ids)
        if item["reason"] not in {
            "publication_status_missing", "publication_status_not_final"
        }:
            raise ValueError("acceptance excluded official reason is invalid")
    excluded_games = lineage["excluded_games"]
    if type(excluded_games) is not list:
        raise ValueError("acceptance excluded official games must be a list")
    individually_excluded = set()
    observed_excluded_games_by_date = {}
    for raw in excluded_games:
        item = _mapping(raw, "acceptance excluded official game")
        _closed(
            item,
            _OFFICIAL_EXCLUDED_GAME_FIELDS,
            "acceptance excluded official game",
        )
        game_date = _text(item["game_date"], "excluded official game_date")
        date.fromisoformat(game_date)
        game_id = _text(item["game_id"], "excluded official game_id")
        if (
            game_date not in publication_hash_by_date
            or item["publication_sha256"] != publication_hash_by_date[game_date]
            or game_id in seen_games
            or game_id in excluded_publication_games
            or game_id in individually_excluded
        ):
            raise ValueError("acceptance excluded official game lineage is invalid")
        _hash(item["publication_sha256"], "excluded official game publication")
        if item["reason"] not in {
            "official_status_missing", "official_status_not_final"
        }:
            raise ValueError("acceptance excluded official game reason is invalid")
        individually_excluded.add(game_id)
        observed_excluded_games_by_date.setdefault(game_date, set()).add(game_id)
    if {
        game_date: frozenset(game_ids)
        for game_date, game_ids in observed_excluded_games_by_date.items()
        if game_ids
    } != {
        game_date: game_ids
        for game_date, game_ids in expected_excluded_games_by_date.items()
        if game_ids
    }:
        raise ValueError("acceptance excluded official game identities are incomplete")
    if sorted(publication_hashes) != hashes:
        raise ValueError("acceptance official publication hashes are inconsistent")
    counts = {
        name: _nonnegative_int(lineage[name], f"official result {name}")
        for name in (
            "publication_count", "game_count", "excluded_publication_count",
            "excluded_game_count",
        )
    }
    if (
        counts["publication_count"] != len(publications) + len(excluded)
        or counts["game_count"] != len(seen_games)
        or counts["excluded_publication_count"] != len(excluded)
        or counts["excluded_game_count"]
        != len(excluded_publication_games) + len(individually_excluded)
    ):
        raise ValueError("acceptance official result denominators are inconsistent")
    return seen_games


def _validate_replay_root_lineage(value, *, expected_variant):
    root = _mapping(value, f"acceptance {expected_variant} replay root")
    _closed(
        root,
        _REPLAY_ROOT_LINEAGE_FIELDS,
        f"acceptance {expected_variant} replay root",
    )
    if root["variant"] != expected_variant:
        raise ValueError("acceptance replay root variant mismatch")
    for field in (
        "sha256", "rows_file_sha256", "snapshot_identity_sha256",
        "config_sha256", "fitted_sha256",
    ):
        _hash(root[field], f"acceptance replay root {field}")
    _commit_hash(root["compiler_commit"], "acceptance replay compiler_commit")
    _commit_hash(root["simulator_commit"], "acceptance replay simulator_commit")
    _text(root["model_revision"], "acceptance replay model_revision")
    if type(root["seed"]) is not int or isinstance(root["seed"], bool):
        raise ValueError("acceptance replay seed is invalid")
    components = replay_variant_components(expected_variant)
    _validate_replay_artifact_lineage(root["artifact_lineage"], components=components)
    for field in ("candidate_n", "eligible_n", "excluded_n"):
        if type(root[field]) is not int or root[field] < 0:
            raise ValueError(f"acceptance replay {field} is invalid")
    if root["candidate_n"] != root["eligible_n"] + root["excluded_n"]:
        raise ValueError("acceptance replay denominators are inconsistent")
    exclusions = root["exclusions"]
    if type(exclusions) is not list or len(exclusions) != root["excluded_n"]:
        raise ValueError("acceptance replay exclusions are inconsistent")
    excluded_game_ids = set()
    for exclusion in exclusions:
        item = _mapping(exclusion, "acceptance replay exclusion")
        _closed(item, frozenset({"game_id", "reason"}), "acceptance replay exclusion")
        game_id = _text(item["game_id"], "acceptance replay exclusion game_id")
        if game_id in excluded_game_ids:
            raise ValueError("acceptance replay exclusion game identity is duplicate")
        excluded_game_ids.add(game_id)
        _text(item["reason"], "acceptance replay exclusion reason")
    rows = root["rows"]
    if type(rows) is not list or len(rows) != root["eligible_n"]:
        raise ValueError("acceptance replay row index is inconsistent")
    row_game_ids = set()
    for raw in rows:
        item = _mapping(raw, "acceptance replay row index")
        _closed(item, _REPLAY_ROOT_ROW_FIELDS, "acceptance replay row index")
        game_id = _text(item["game_id"], "acceptance replay row game_id")
        if game_id in row_game_ids or game_id in excluded_game_ids:
            raise ValueError("acceptance replay row identity is duplicate or excluded")
        row_game_ids.add(game_id)
        game_date = _text(
            item["game_date"], "acceptance replay row game_date"
        )
        parsed_date = date.fromisoformat(game_date)
        pitch = _aware_datetime(
            item["scheduled_first_pitch"],
            "acceptance replay row scheduled_first_pitch",
        )
        if pitch.date() != parsed_date:
            raise ValueError("acceptance replay row date identity is invalid")
        _hash(item["sha256"], "acceptance replay row sha256")
        home = _text(item["home_team"], "acceptance replay row home_team")
        away = _text(item["away_team"], "acceptance replay row away_team")
        if home == away:
            raise ValueError("acceptance replay row team identity is invalid")
        products = _text_list(
            item["product_ids"], "acceptance replay row product_ids"
        )
        if not products or products != sorted(set(products)):
            raise ValueError("acceptance replay row product identities are invalid")
        _hash(item["late_draws_sha256"], "acceptance replay late draws sha256")
        _hash(item["score_array_sha256"], "acceptance replay score array sha256")
    return root


def _validate_acceptance_component_report(
    name, value, *, root, baseline_root, cohorts, bootstrap,
    official_game_dates
):
    report = _mapping(value, f"acceptance {name} metrics")
    if root is None:
        _closed(
            report,
            _OMITTED_COMPONENT_REPORT_FIELDS,
            f"acceptance omitted {name} metrics",
        )
        if (
            report["component"] != name
            or report["status"] != "deferred"
            or report["reason"] != "candidate_root_not_supplied"
            or cohorts != {}
        ):
            raise ValueError(f"acceptance omitted {name} report is invalid")
        return report
    if name == "combined":
        return _validate_combined_report(
            report,
            cohorts,
            root=root,
            baseline_root=baseline_root,
            bootstrap=bootstrap,
            official_game_dates=official_game_dates,
        )
    expected_fields = (
        _FIRST_FIVE_REPORT_FIELDS if name == "first_five" else _COMPONENT_REPORT_FIELDS
    )
    _closed(report, expected_fields, f"acceptance {name} metrics")
    if report["component"] != name:
        raise ValueError(f"acceptance {name} component is invalid")
    if report["status"] not in DECISION_STATUSES:
        raise ValueError(f"acceptance {name} status is invalid")
    phases = _mapping(report["phases"], f"acceptance {name} phases")
    _closed(
        phases,
        frozenset({"initial_validation", "frozen_replay"}),
        f"acceptance {name} phases",
    )
    component_cohorts = _mapping(cohorts, f"acceptance {name} cohorts")
    _closed(
        component_cohorts,
        frozenset({"initial_validation", "frozen_replay"}),
        f"acceptance {name} cohorts",
    )
    phase_game_ids = []
    for phase_name in ("initial_validation", "frozen_replay"):
        cohort = _validate_cohort_report(
            component_cohorts[phase_name], phase_name
        )
        phase_game_ids.append(frozenset(cohort["included_game_ids"]))
        _validate_component_phase(
            name,
            phases[phase_name],
            phase_name,
            bootstrap=bootstrap,
            cohort=cohort,
            candidate_root=root,
            baseline_root=baseline_root,
            official_game_dates=official_game_dates,
        )
    if phase_game_ids[0].intersection(phase_game_ids[1]):
        raise ValueError(f"acceptance {name} phase populations overlap")
    gates = _mapping(report["gates"], f"acceptance {name} gates")
    required = {
        "first_five": {"pregame_feature_lineage", "candidate_specific_exclusion"},
        "handoff": {"late_draw_byte_identity", "candidate_specific_exclusion"},
        "run_conversion": {
            "raw_probability_byte_identity", "per_product_brier_byte_identity",
            "score_array_byte_identity", "candidate_specific_exclusion",
        },
    }[name]
    _closed(gates, frozenset(required), f"acceptance {name} gates")
    exclusion_gates = _mapping(
        gates["candidate_specific_exclusion"],
        f"acceptance {name} candidate exclusion gates",
    )
    _closed(
        exclusion_gates,
        frozenset({"initial_validation", "frozen_replay"}),
        f"acceptance {name} candidate exclusion gates",
    )
    for phase_name in ("initial_validation", "frozen_replay"):
        cohort_gate = dict(component_cohorts[phase_name]["candidate_exclusion_gate"])
        if component_cohorts[phase_name]["denominators"]["baseline_eligible_games"] == 0:
            cohort_gate["passed"] = None
        _validate_exact_gate(
            exclusion_gates[phase_name],
            cohort_gate,
            f"acceptance {name} {phase_name} candidate exclusion gate",
        )

    invariant_passed = []
    if name == "first_five":
        lineage = _mapping(gates["pregame_feature_lineage"], "pregame lineage gate")
        _closed(
            lineage,
            frozenset({"passed", "hindsight_fields"}),
            "pregame lineage gate",
        )
        hindsight = _text_list(lineage["hindsight_fields"], "hindsight fields")
        if len(set(hindsight)) != len(hindsight) or lineage["passed"] is not (not hindsight):
            raise ValueError("acceptance pregame lineage gate is inconsistent")
        invariant_passed.append(lineage["passed"])
        diagnostics = _mapping(report["diagnostic_slices"], "first-five diagnostics")
        _closed(diagnostics, frozenset({"repeated_error"}), "first-five diagnostics")
        repeated = _mapping(diagnostics["repeated_error"], "first-five repeated-error diagnostics")
        _closed(
            repeated,
            frozenset({"initial_validation", "frozen_replay"}),
            "first-five repeated-error diagnostics",
        )
        for phase_name, diagnostic in repeated.items():
            diagnostic = _mapping(diagnostic, "first-five repeated-error diagnostic")
            _closed(
                diagnostic,
                frozenset({"row_count", "acceptance_gate"}),
                "first-five repeated-error diagnostic",
            )
            count = _nonnegative_int(
                diagnostic["row_count"], "first-five repeated-error rows"
            )
            if (
                diagnostic["acceptance_gate"] is not False
                or count > phases[phase_name]["denominators"]["candidate_rows"]
            ):
                raise ValueError("first-five repeated-error diagnostic is invalid")
    elif name == "handoff":
        identity = _mapping(gates["late_draw_byte_identity"], "late draw identity gate")
        _closed(
            identity,
            frozenset({"passed", "compared_rows", "mismatch_rows"}),
            "late draw identity gate",
        )
        compared = _nonnegative_int(identity["compared_rows"], "late draw compared rows")
        mismatches = _nonnegative_int(identity["mismatch_rows"], "late draw mismatches")
        population = [
            row
            for phase in phases.values()
            for row in phase["population_identities"]["candidate_rows"]
        ]
        expected_compared = len(population)
        expected_mismatches = sum(
            row["baseline_late_draws_sha256"]
            != row["candidate_late_draws_sha256"]
            for row in population
        )
        if (
            compared != expected_compared
            or mismatches != expected_mismatches
            or identity["passed"] is not (expected_mismatches == 0)
        ):
            raise ValueError("late draw identity denominator is inconsistent")
        invariant_passed.append(identity["passed"])
    else:
        for gate_name in (
            "raw_probability_byte_identity",
            "per_product_brier_byte_identity",
            "score_array_byte_identity",
        ):
            identity = _mapping(gates[gate_name], f"{gate_name} gate")
            _closed(
                identity,
                frozenset({"passed", "compared_rows", "mismatch_rows"}),
                f"{gate_name} gate",
            )
            compared = _nonnegative_int(
                identity["compared_rows"], f"{gate_name} compared rows"
            )
            mismatches = _nonnegative_int(
                identity["mismatch_rows"], f"{gate_name} mismatches"
            )
            population_name = (
                "candidate_products"
                if gate_name == "score_array_byte_identity"
                else "active_non_push"
            )
            population = [
                row
                for phase in phases.values()
                for row in phase["population_identities"][population_name]
            ]
            hash_fields = {
                "raw_probability_byte_identity": (
                    "baseline_raw_probability_sha256",
                    "candidate_raw_probability_sha256",
                ),
                "per_product_brier_byte_identity": (
                    "baseline_brier_sha256", "candidate_brier_sha256",
                ),
                "score_array_byte_identity": (
                    "baseline_score_array_sha256", "candidate_score_array_sha256",
                ),
            }[gate_name]
            expected_mismatches = sum(
                row[hash_fields[0]] != row[hash_fields[1]] for row in population
            )
            if (
                compared != len(population)
                or mismatches != expected_mismatches
                or identity["passed"] is not (expected_mismatches == 0)
            ):
                raise ValueError(f"{gate_name} evidence is inconsistent")
            invariant_passed.append(identity["passed"])

    exclusion_passed = [
        gate["passed"] for gate in exclusion_gates.values()
        if gate["passed"] is not None
    ]
    floor_missing = any(
        phase["floor_gate"]["passed"] is not True for phase in phases.values()
    )
    phase_failure = any(
        gate["passed"] is not True
        for phase in phases.values()
        for gate in phase["gates"].values()
    )
    top_failure = (
        any(value is False for value in invariant_passed)
        or any(value is False for value in exclusion_passed)
    )
    derived_status = (
        "failed" if top_failure
        else "deferred" if floor_missing
        else "failed" if phase_failure
        else "passed"
    )
    if report["status"] != derived_status:
        raise ValueError(f"acceptance {name} status is inconsistent")
    return report


def _validate_combined_report(
    report, cohorts, *, root, baseline_root, bootstrap, official_game_dates
):
    _closed(
        report,
        frozenset({
            "component", "status", "independent_component_statuses",
            "component_metrics",
        }),
        "acceptance combined metrics",
    )
    if report["component"] != "combined" or report["status"] not in DECISION_STATUSES:
        raise ValueError("acceptance combined report is invalid")
    statuses = _mapping(
        report["independent_component_statuses"],
        "acceptance combined independent statuses",
    )
    _closed(statuses, frozenset(COMPONENTS), "acceptance combined independent statuses")
    metrics = _mapping(report["component_metrics"], "acceptance combined component metrics")
    _closed(metrics, frozenset(COMPONENTS), "acceptance combined component metrics")
    cohort_map = _mapping(cohorts, "acceptance combined cohorts")
    _closed(cohort_map, frozenset(COMPONENTS), "acceptance combined cohorts")
    if any(value not in DECISION_STATUSES for value in statuses.values()):
        raise ValueError("acceptance combined independent status is invalid")
    component_statuses = []
    for name in COMPONENTS:
        component = _validate_acceptance_component_report(
            name,
            metrics[name],
            root=root,
            baseline_root=baseline_root,
            cohorts=cohort_map[name],
            bootstrap=bootstrap,
            official_game_dates=official_game_dates,
        )
        component_statuses.append(component["status"])
    derived = (
        "failed" if "failed" in (*statuses.values(), *component_statuses)
        else "deferred" if "deferred" in (*statuses.values(), *component_statuses)
        else "passed"
    )
    if report["status"] != derived:
        raise ValueError("acceptance combined status is inconsistent")
    return report


def _validate_cohort_report(value, phase_name):
    cohort = _mapping(value, f"acceptance {phase_name} cohort")
    _closed(cohort, _COHORT_FIELDS, f"acceptance {phase_name} cohort")
    if cohort["phase"] != phase_name:
        raise ValueError("acceptance cohort phase is invalid")
    available = _text_list(cohort["available_game_ids"], "cohort available game_ids")
    included = _text_list(cohort["included_game_ids"], "cohort included game_ids")
    if len(set(available)) != len(available) or len(set(included)) != len(included):
        raise ValueError("acceptance cohort game_ids contain duplicates")
    exclusions = cohort["exclusions"]
    if type(exclusions) is not list:
        raise ValueError("acceptance cohort exclusions must be a list")
    excluded_ids = set()
    reason_counts = {name: 0 for name in (
        "baseline_missing", "official_result_missing", "candidate_missing"
    )}
    for exclusion in exclusions:
        item = _mapping(exclusion, "acceptance cohort exclusion")
        _closed(item, frozenset({"game_id", "reason"}), "acceptance cohort exclusion")
        game_id = _text(item["game_id"], "acceptance cohort exclusion game_id")
        reason = _text(item["reason"], "acceptance cohort exclusion reason")
        if game_id in excluded_ids or reason not in reason_counts:
            raise ValueError("acceptance cohort exclusion is invalid or duplicate")
        excluded_ids.add(game_id)
        reason_counts[reason] += 1
    denominators = _mapping(cohort["denominators"], "acceptance cohort denominators")
    _closed(denominators, _COHORT_DENOMINATOR_FIELDS, "acceptance cohort denominators")
    for field in (
        "available_games", "baseline_eligible_games", "paired_games",
        "candidate_specific_exclusions",
    ):
        if type(denominators[field]) is not int or denominators[field] < 0:
            raise ValueError(f"acceptance cohort {field} is invalid")
    rate = _finite_metric(
        denominators["candidate_specific_exclusion_rate"],
        "candidate_specific_exclusion_rate",
    )
    expected_rate = (
        denominators["candidate_specific_exclusions"]
        / denominators["baseline_eligible_games"]
        if denominators["baseline_eligible_games"]
        else 0.0
    )
    if (
        denominators["available_games"] != len(available)
        or denominators["paired_games"] != len(included)
        or rate != expected_rate
        or not set(included).issubset(available)
        or not excluded_ids.issubset(available)
        or set(included).intersection(excluded_ids)
        or set(included) | excluded_ids != set(available)
        or denominators["baseline_eligible_games"]
        != len(included) + reason_counts["candidate_missing"]
        or denominators["candidate_specific_exclusions"]
        != reason_counts["candidate_missing"]
    ):
        raise ValueError("acceptance cohort denominators are inconsistent")
    gate = _mapping(cohort["candidate_exclusion_gate"], "candidate exclusion gate")
    _closed(gate, _EXCLUSION_GATE_FIELDS, "candidate exclusion gate")
    if gate["maximum"] != 0.10 or gate["actual"] != rate:
        raise ValueError("acceptance candidate exclusion gate is inconsistent")
    expected_pass = denominators["baseline_eligible_games"] > 0 and rate <= 0.10
    if gate["passed"] is not expected_pass:
        raise ValueError("acceptance candidate exclusion decision is inconsistent")
    material = {
        "phase": phase_name,
        "available_game_ids": available,
        "included_game_ids": included,
        "exclusions": exclusions,
    }
    if canonical_json_hash(material) != cohort["cohort_sha256"]:
        raise ValueError("acceptance component cohort_sha256 mismatch")
    _hash(cohort["cohort_sha256"], "acceptance component cohort_sha256")
    diagnostics = _mapping(cohort["diagnostic_slices"], "cohort diagnostics")
    _closed(diagnostics, frozenset({"repeated_error"}), "cohort diagnostics")
    repeated = _mapping(diagnostics["repeated_error"], "cohort repeated-error diagnostics")
    _closed(
        repeated,
        frozenset({
            "available_game_ids", "available_row_count", "game_ids", "row_count",
            "acceptance_gate",
        }),
        "cohort repeated-error diagnostics",
    )
    diagnostic_available = _text_list(
        repeated["available_game_ids"], "diagnostic available game_ids"
    )
    diagnostic_included = _text_list(repeated["game_ids"], "diagnostic game_ids")
    if (
        len(set(diagnostic_available)) != len(diagnostic_available)
        or len(set(diagnostic_included)) != len(diagnostic_included)
        or not set(diagnostic_available).issubset(available)
        or not set(diagnostic_included).issubset(included)
        or not set(diagnostic_included).issubset(diagnostic_available)
        or repeated["available_row_count"] != len(diagnostic_available)
        or repeated["row_count"] != len(diagnostic_included)
        or repeated["acceptance_gate"] is not False
    ):
        raise ValueError("cohort repeated-error diagnostic is inconsistent")
    return cohort


def _text_list(value, label):
    if type(value) is not list or any(type(item) is not str or not item for item in value):
        raise ValueError(f"{label} must be a list of text values")
    return list(value)


def _validate_component_phase(
    name,
    value,
    phase_name,
    *,
    bootstrap,
    cohort,
    candidate_root,
    baseline_root,
    official_game_dates,
):
    phase = _mapping(value, f"acceptance {name} {phase_name} phase")
    required = {
        "first_five": {
            "phase", "denominators", "exclusion_reasons", "blocks",
            "score_row_identities", "market_row_identities", "floor_gate",
            "metrics", "gates",
        },
        "handoff": {
            "population_identities", "denominators", "exclusion_reasons",
            "floor_gate", "metrics", "gates",
        },
        "run_conversion": {
            "population_identities", "denominators", "exclusion_reasons",
            "floor_gate", "metrics", "gates",
        },
    }[name]
    _closed(phase, frozenset(required), f"acceptance {name} {phase_name} phase")
    if name == "first_five" and phase["phase"] != phase_name:
        raise ValueError("acceptance first-five phase identity is invalid")
    denominators = _mapping(phase["denominators"], f"acceptance {name} denominators")
    exclusions = _mapping(
        phase["exclusion_reasons"], f"acceptance {name} exclusion reasons"
    )
    floor = _mapping(phase["floor_gate"], f"acceptance {name} floor gate")
    metrics = _mapping(phase["metrics"], f"acceptance {name} phase metrics")
    gates = _mapping(phase["gates"], f"acceptance {name} phase gates")
    mandatory_metrics = {
        "first_five": {
            "signed_bias", "block_signed_bias", "scoring_share_error",
            "first_five_mae_delta", "first_five_brier_delta",
            "full_game_total_mae_delta", "five_bin_ece", "selection_share",
        },
        "handoff": {"bridge_mae_delta", "q90_coverage", "q90_pinball"},
        "run_conversion": {
            "retention", "complete_baseline_brier", "retained_brier",
            "rejected_brier", "selective_brier_delta", "overlap_games",
        },
    }[name]
    if set(metrics) != mandatory_metrics:
        raise ValueError(f"acceptance {name} metric bundle is incomplete")
    mandatory_gates = {
        "first_five": {
            "absolute_signed_bias", "block_absolute_signed_bias",
            "scoring_share_error", "first_five_mae_point_improvement",
            "first_five_mae_upper_delta", "first_five_brier_upper_delta",
            "full_game_total_mae_upper_delta", "five_bin_ece",
        },
        "handoff": {
            "bridge_mae_nonregression", "bridge_mae_upper_delta",
            "q90_coverage", "q90_pinball_improvement",
        },
        "run_conversion": {
            "retention_partition", "retention", "retained_brier_improvement",
            "selective_brier_upper_delta", "rejected_brier_worse",
        },
    }[name]
    if set(gates) != mandatory_gates:
        raise ValueError(f"acceptance {name} gate bundle is incomplete")
    if name == "first_five":
        _validate_first_five_phase_contract(
            phase,
            denominators,
            exclusions,
            floor,
            metrics,
            gates,
            phase_name=phase_name,
            bootstrap=bootstrap,
            cohort=cohort,
            candidate_root=candidate_root,
            baseline_root=baseline_root,
            official_game_dates=official_game_dates,
        )
    elif name == "handoff":
        _validate_handoff_phase_contract(
            phase,
            denominators,
            exclusions,
            floor,
            metrics,
            gates,
            phase_name=phase_name,
            bootstrap=bootstrap,
            cohort=cohort,
            candidate_root=candidate_root,
            baseline_root=baseline_root,
            official_game_dates=official_game_dates,
        )
    else:
        _validate_conversion_phase_contract(
            phase,
            denominators,
            exclusions,
            floor,
            metrics,
            gates,
            phase_name=phase_name,
            bootstrap=bootstrap,
            cohort=cohort,
            candidate_root=candidate_root,
            baseline_root=baseline_root,
            official_game_dates=official_game_dates,
        )


def _validate_first_five_phase_contract(
    phase,
    denominators,
    exclusions,
    floor,
    metrics,
    gates,
    *,
    phase_name,
    bootstrap,
    cohort,
    candidate_root,
    baseline_root,
    official_game_dates,
):
    denominator_fields = frozenset({
        "candidate_rows", "score_rows", "market_rows", "excluded_score_rows",
        "excluded_market_rows",
    })
    _closed(denominators, denominator_fields, "acceptance first-five denominators")
    counts = {
        name: _nonnegative_int(value, f"first-five {name}")
        for name, value in denominators.items()
    }
    if (
        counts["candidate_rows"]
        != counts["score_rows"] + counts["excluded_score_rows"]
        or counts["score_rows"]
        != counts["market_rows"] + counts["excluded_market_rows"]
    ):
        raise ValueError("acceptance first-five denominators are inconsistent")

    included = _text_list(
        cohort["included_game_ids"], "first-five cohort included game_ids"
    )
    baseline_rows = _replay_root_row_index(baseline_root)
    candidate_rows = _replay_root_row_index(candidate_root)
    if (
        counts["candidate_rows"] != len(included)
        or not set(included).issubset(baseline_rows)
        or not set(included).issubset(candidate_rows)
        or not set(included).issubset(official_game_dates)
    ):
        raise ValueError("acceptance first-five cohort is not bound to replay rows")
    _validate_phase_cohort_date_lineage(
        included,
        phase_name=phase_name,
        baseline_rows=baseline_rows,
        candidate_rows=candidate_rows,
        official_game_dates=official_game_dates,
    )
    score_identities = _validate_first_five_metric_identities(
        phase["score_row_identities"],
        label="score",
        phase_name=phase_name,
        cohort_game_ids=frozenset(included),
        baseline_rows=baseline_rows,
        candidate_rows=candidate_rows,
        official_game_dates=official_game_dates,
    )
    market_identities = _validate_first_five_metric_identities(
        phase["market_row_identities"],
        label="market",
        phase_name=phase_name,
        cohort_game_ids=frozenset(included),
        baseline_rows=baseline_rows,
        candidate_rows=candidate_rows,
        official_game_dates=official_game_dates,
    )
    if (
        len(score_identities) != counts["score_rows"]
        or len(market_identities) != counts["market_rows"]
    ):
        raise ValueError("acceptance first-five metric identity counts are inconsistent")
    score_by_game = {item["game_id"]: item for item in score_identities}
    for item in market_identities:
        score = score_by_game.get(item["game_id"])
        if (
            item["product_id"] != "first_five_total"
            or score is None
            or {key: item[key] for key in _METRIC_ROW_IDENTITY_FIELDS} != score
        ):
            raise ValueError("acceptance first-five market identity is not a score row")

    _closed(exclusions, frozenset({"score", "market"}), "first-five exclusion reasons")
    for label in ("score", "market"):
        _validate_reason_counts(exclusions[label], f"first-five {label} exclusions")
    if (
        sum(exclusions["score"].values()) != counts["excluded_score_rows"]
        or sum(exclusions["market"].values()) != counts["excluded_market_rows"]
    ):
        raise ValueError("acceptance first-five exclusion counts are inconsistent")
    required_score, required_market, block_floor = (
        (100, 60, 30) if phase_name == "initial_validation" else (50, 30, 15)
    )
    _closed(
        floor,
        frozenset({
            "passed", "required_score_rows", "required_market_rows",
            "actual_score_rows", "actual_market_rows",
        }),
        "first-five floor gate",
    )
    floor_passed = (
        counts["score_rows"] >= required_score
        and counts["market_rows"] >= required_market
    )
    if (
        floor["required_score_rows"] != required_score
        or floor["required_market_rows"] != required_market
        or floor["actual_score_rows"] != counts["score_rows"]
        or floor["actual_market_rows"] != counts["market_rows"]
        or floor["passed"] is not floor_passed
    ):
        raise ValueError("acceptance first-five floor decision is inconsistent")
    _validate_first_five_metrics(
        metrics,
        bootstrap=bootstrap,
        include_block_bias=True,
        score_rows=counts["score_rows"],
        market_rows=counts["market_rows"],
    )
    blocks = phase["blocks"]
    if type(blocks) is not list:
        raise ValueError("acceptance first-five blocks must be a list")
    expected_block_count = 3 if counts["score_rows"] >= 3 * block_floor else 0
    if len(blocks) != expected_block_count:
        raise ValueError("acceptance first-five chronological block count is invalid")
    block_bias = metrics["block_signed_bias"]
    block_score_rows = 0
    block_market_rows = 0
    score_offset = 0
    for index, block in enumerate(blocks, 1):
        bound = _mapping(block, "acceptance first-five block")
        _closed(
            bound,
            frozenset({
                "index", "row_count", "start", "end", "game_ids",
                "score_row_identities", "market_row_identities",
                "denominators", "metrics",
            }),
            "acceptance first-five block",
        )
        game_ids = _text_list(bound["game_ids"], "first-five block game_ids")
        expected_scores = score_identities[
            score_offset:score_offset + len(game_ids)
        ]
        score_offset += len(game_ids)
        expected_game_ids = [item["game_id"] for item in expected_scores]
        expected_game_set = frozenset(expected_game_ids)
        expected_markets = [
            item
            for item in market_identities
            if item["game_id"] in expected_game_set
        ]
        if (
            game_ids != expected_game_ids
            or bound["score_row_identities"] != expected_scores
            or bound["market_row_identities"] != expected_markets
        ):
            raise ValueError(
                "acceptance first-five blocks are not an exact metric partition"
            )
        block_denominators = _mapping(
            bound["denominators"], "first-five block denominators"
        )
        _closed(
            block_denominators,
            frozenset({"score_rows", "market_rows"}),
            "first-five block denominators",
        )
        if (
            bound["index"] != index
            or bound["row_count"] != len(expected_scores)
            or block_denominators["score_rows"] != len(expected_scores)
            or block_denominators["market_rows"] != len(expected_markets)
            or len(expected_scores) < block_floor
        ):
            raise ValueError("acceptance first-five block denominators are inconsistent")
        block_score_rows += block_denominators["score_rows"]
        block_market_rows += block_denominators["market_rows"]
        for edge in ("start", "end"):
            point = _mapping(bound[edge], f"first-five block {edge}")
            _closed(
                point,
                frozenset({"game_date", "game_id"}),
                f"first-five block {edge}",
            )
        expected_start = {
            "game_date": expected_scores[0]["game_date"],
            "game_id": expected_scores[0]["game_id"],
        }
        expected_end = {
            "game_date": expected_scores[-1]["game_date"],
            "game_id": expected_scores[-1]["game_id"],
        }
        if bound["start"] != expected_start or bound["end"] != expected_end:
            raise ValueError("acceptance first-five block boundary is inconsistent")
        block_metrics = _mapping(bound["metrics"], "first-five block metrics")
        _validate_first_five_metrics(
            block_metrics,
            bootstrap=bootstrap,
            include_block_bias=False,
            score_rows=block_denominators["score_rows"],
            market_rows=block_denominators["market_rows"],
        )
        if (
            index > len(block_bias)
            or block_bias[index - 1].get("index") != index
            or block_bias[index - 1].get("candidate")
            != block_metrics["signed_bias"]["candidate"]
        ):
            raise ValueError("acceptance first-five block bias is inconsistent")
    if blocks:
        expected_sizes = [
            counts["score_rows"] // 3
            + (1 if index < counts["score_rows"] % 3 else 0)
            for index in range(3)
        ]
        if (
            [block["row_count"] for block in blocks] != expected_sizes
            or block_score_rows != counts["score_rows"]
            or block_market_rows != counts["market_rows"]
            or score_offset != len(score_identities)
        ):
            raise ValueError("acceptance first-five block totals are inconsistent")
    expected_gate_values = {
        "absolute_signed_bias": _bounded_gate_result(
            metrics["signed_bias"]["candidate"], maximum=0.35, absolute=True
        ),
        "block_absolute_signed_bias": {
            "passed": (
                all(abs(item["candidate"]) <= 0.50 for item in block_bias)
                if len(block_bias) == 3 else None
            ),
            "maximum": 0.50,
        },
        "scoring_share_error": _bounded_gate_result(
            metrics["scoring_share_error"], maximum=0.05, absolute=True
        ),
        "first_five_mae_point_improvement": _comparison_gate_result(
            metrics["first_five_mae_delta"], strict=True
        ),
        "first_five_mae_upper_delta": _interval_gate_result(
            metrics["first_five_mae_delta"], maximum=0.05
        ),
        "first_five_brier_upper_delta": _interval_gate_result(
            metrics["first_five_brier_delta"], maximum=0.01
        ),
        "full_game_total_mae_upper_delta": _interval_gate_result(
            metrics["full_game_total_mae_delta"], maximum=0.10
        ),
        "five_bin_ece": _bounded_gate_result(
            metrics["five_bin_ece"]["candidate"], maximum=0.08
        ),
    }
    _require_gate_results(gates, expected_gate_values, floor_passed=floor_passed)


def _replay_root_row_index(root):
    return {item["game_id"]: item for item in root["rows"]}


def _validate_phase_cohort_date_lineage(
    game_ids, *, phase_name, baseline_rows, candidate_rows,
    official_game_dates,
):
    phase_start, phase_end = _ACCEPTANCE_PHASE_WINDOWS[phase_name]
    for game_id in game_ids:
        baseline = baseline_rows[game_id]
        candidate = candidate_rows[game_id]
        game_date_text = baseline["game_date"]
        game_date = date.fromisoformat(game_date_text)
        if (
            candidate["game_date"] != game_date_text
            or official_game_dates.get(game_id) != game_date_text
            or candidate["scheduled_first_pitch"]
            != baseline["scheduled_first_pitch"]
            or not phase_start <= game_date <= phase_end
        ):
            raise ValueError(
                "acceptance phase date lineage does not match replay and official roots"
            )


def _validate_first_five_metric_identities(
    value,
    *,
    label,
    phase_name,
    cohort_game_ids,
    baseline_rows,
    candidate_rows,
    official_game_dates,
):
    if type(value) is not list:
        raise ValueError(f"acceptance first-five {label} identities must be a list")
    expected_fields = (
        _MARKET_METRIC_ROW_IDENTITY_FIELDS
        if label == "market"
        else _METRIC_ROW_IDENTITY_FIELDS
    )
    result = []
    seen = set()
    phase_start, phase_end = _ACCEPTANCE_PHASE_WINDOWS[phase_name]
    for raw in value:
        item = _mapping(raw, f"acceptance first-five {label} identity")
        _closed(item, expected_fields, f"acceptance first-five {label} identity")
        game_id = _text(item["game_id"], "first-five metric game_id")
        game_date = date.fromisoformat(
            _text(item["game_date"], "first-five metric game_date")
        )
        baseline_hash = _hash(
            item["baseline_row_sha256"], "first-five baseline row sha256"
        )
        candidate_hash = _hash(
            item["candidate_row_sha256"], "first-five candidate row sha256"
        )
        identity_key = (game_id, item.get("product_id"))
        if (
            identity_key in seen
            or game_id not in cohort_game_ids
            or baseline_rows.get(game_id, {}).get("sha256") != baseline_hash
            or candidate_rows.get(game_id, {}).get("sha256") != candidate_hash
            or baseline_rows.get(game_id, {}).get("game_date")
            != item["game_date"]
            or candidate_rows.get(game_id, {}).get("game_date")
            != item["game_date"]
            or official_game_dates.get(game_id) != item["game_date"]
            or not phase_start <= game_date <= phase_end
        ):
            raise ValueError(
                f"acceptance first-five {label} identity is not bound to cohort/replay"
            )
        seen.add(identity_key)
        if label == "market":
            _text(item["product_id"], "first-five metric product_id")
        result.append(dict(item))
    expected_order = sorted(
        result,
        key=lambda item: (
            item["game_date"], item["game_id"], item.get("product_id", "")
        ),
    )
    if result != expected_order:
        raise ValueError(
            f"acceptance first-five {label} identities are not chronological"
        )
    return result


def _validate_first_five_metrics(
    metrics, *, bootstrap, include_block_bias, score_rows, market_rows
):
    expected = {
        "signed_bias", "scoring_share_error", "first_five_mae_delta",
        "first_five_brier_delta", "full_game_total_mae_delta", "five_bin_ece",
        "selection_share",
    }
    if include_block_bias:
        expected.add("block_signed_bias")
    _closed(metrics, frozenset(expected), "acceptance first-five metric bundle")
    bias = _mapping(metrics["signed_bias"], "first-five signed bias")
    _closed(bias, frozenset({"candidate", "baseline"}), "first-five signed bias")
    for value in bias.values():
        _optional_finite(value, "first-five signed bias")
    if any((value is None) is (score_rows > 0) for value in bias.values()):
        raise ValueError("first-five signed bias denominator is inconsistent")
    share_error = _optional_finite(
        metrics["scoring_share_error"], "first-five scoring share error"
    )
    if share_error is not None and not 0.0 <= share_error <= 1.0:
        raise ValueError("first-five scoring share error is outside [0, 1]")
    for name, rows in (
        ("first_five_mae_delta", score_rows),
        ("first_five_brier_delta", market_rows),
        ("full_game_total_mae_delta", score_rows),
    ):
        _validate_loss_metric(
            metrics[name],
            bootstrap=bootstrap,
            label=name,
            expected_row_count=rows,
            expected_game_count=rows,
        )
    ece = _mapping(metrics["five_bin_ece"], "first-five ECE")
    _closed(ece, frozenset({"candidate", "baseline", "bins"}), "first-five ECE")
    if ece["bins"] != [[0.0, 0.2], [0.2, 0.4], [0.4, 0.6], [0.6, 0.8], [0.8, 1.0]]:
        raise ValueError("acceptance first-five ECE bins are invalid")
    for name in ("candidate", "baseline"):
        value = _optional_finite(ece[name], "first-five ECE")
        if value is not None and not 0.0 <= value <= 1.0:
            raise ValueError("acceptance first-five ECE is outside [0, 1]")
        if (value is None) is (market_rows > 0):
            raise ValueError("acceptance first-five ECE denominator is inconsistent")
    selection = _mapping(metrics["selection_share"], "first-five selection share")
    _closed(selection, frozenset({"over", "under", "acceptance_gate"}), "first-five selection share")
    if selection["acceptance_gate"] is not False:
        raise ValueError("first-five selection share cannot be an acceptance gate")
    for name in ("over", "under"):
        value = _optional_finite(selection[name], "first-five selection share")
        if value is not None and not 0.0 <= value <= 1.0:
            raise ValueError("first-five selection share is outside [0, 1]")
    selection_values = (selection["over"], selection["under"])
    if market_rows == 0:
        if selection_values != (None, None):
            raise ValueError("first-five selection denominator is inconsistent")
    elif (
        None in selection_values
        or not math.isclose(sum(selection_values), 1.0, rel_tol=0.0, abs_tol=1e-12)
    ):
        raise ValueError("first-five selection shares are inconsistent")
    if include_block_bias:
        block_bias = metrics["block_signed_bias"]
        if type(block_bias) is not list:
            raise ValueError("first-five block bias must be a list")
        for index, item in enumerate(block_bias, 1):
            item = _mapping(item, "first-five block bias")
            _closed(item, frozenset({"index", "candidate"}), "first-five block bias")
            if item["index"] != index:
                raise ValueError("first-five block bias index is invalid")
            _finite_metric(item["candidate"], "first-five block bias")


def _validate_phase_population_identities(
    value, *, fields, kind, phase_name, cohort, candidate_root, baseline_root,
    official_game_dates,
):
    if type(value) is not list:
        raise ValueError(f"acceptance {kind} population must be a list")
    included = _text_list(
        cohort["included_game_ids"], f"{kind} cohort included game_ids"
    )
    included_set = frozenset(included)
    baseline_rows = _replay_root_row_index(baseline_root)
    candidate_rows = _replay_root_row_index(candidate_root)
    if (
        not included_set.issubset(baseline_rows)
        or not included_set.issubset(candidate_rows)
        or not included_set.issubset(official_game_dates)
    ):
        raise ValueError(f"acceptance {kind} cohort is not bound to replay rows")
    _validate_phase_cohort_date_lineage(
        included,
        phase_name=phase_name,
        baseline_rows=baseline_rows,
        candidate_rows=candidate_rows,
        official_game_dates=official_game_dates,
    )
    result = {}
    ordered = []
    phase_start, phase_end = _ACCEPTANCE_PHASE_WINDOWS[phase_name]
    for raw in value:
        item = _mapping(raw, f"acceptance {kind} population identity")
        _closed(item, fields, f"acceptance {kind} population identity")
        game_id = _text(item["game_id"], f"{kind} population game_id")
        game_date = date.fromisoformat(
            _text(item["game_date"], f"{kind} population game_date")
        )
        baseline = baseline_rows.get(game_id)
        candidate = candidate_rows.get(game_id)
        member = _text(
            item["team_id" if kind == "handoff" else "product_id"],
            f"{kind} population member",
        )
        key = (game_id, member)
        if (
            key in result
            or game_id not in included_set
            or game_id not in official_game_dates
            or baseline is None
            or candidate is None
            or item["baseline_row_sha256"] != baseline["sha256"]
            or item["candidate_row_sha256"] != candidate["sha256"]
            or item["game_date"] != baseline["game_date"]
            or item["game_date"] != candidate["game_date"]
            or item["game_date"] != official_game_dates[game_id]
            or not phase_start <= game_date <= phase_end
        ):
            raise ValueError(
                f"acceptance {kind} population is not bound to cohort/replay"
            )
        _hash(item["baseline_row_sha256"], f"{kind} baseline row sha256")
        _hash(item["candidate_row_sha256"], f"{kind} candidate row sha256")
        if kind == "handoff":
            if (
                {baseline["home_team"], baseline["away_team"]}
                != {candidate["home_team"], candidate["away_team"]}
                or member not in {baseline["home_team"], baseline["away_team"]}
                or item["baseline_late_draws_sha256"]
                != baseline["late_draws_sha256"]
                or item["candidate_late_draws_sha256"]
                != candidate["late_draws_sha256"]
            ):
                raise ValueError("acceptance handoff population identity mismatch")
            _hash(item["baseline_late_draws_sha256"], "handoff baseline late draws")
            _hash(item["candidate_late_draws_sha256"], "handoff candidate late draws")
        else:
            if (
                baseline["product_ids"] != candidate["product_ids"]
                or member not in baseline["product_ids"]
                or item["baseline_score_array_sha256"]
                != baseline["score_array_sha256"]
                or item["candidate_score_array_sha256"]
                != candidate["score_array_sha256"]
            ):
                raise ValueError("acceptance conversion population identity mismatch")
            for field in (
                "baseline_raw_probability_sha256",
                "candidate_raw_probability_sha256",
                "baseline_score_array_sha256",
                "candidate_score_array_sha256",
            ):
                _hash(item[field], f"conversion {field}")
            for field in ("baseline_brier_sha256", "candidate_brier_sha256"):
                _optional_hash(item[field], f"conversion {field}")
        result[key] = dict(item)
        ordered.append(dict(item))
    if ordered != sorted(
        ordered,
        key=lambda item: (
            item["game_date"], item["game_id"],
            item["team_id" if kind == "handoff" else "product_id"],
        ),
    ):
        raise ValueError(f"acceptance {kind} population is not chronological")
    expected_keys = {
        (game_id, member)
        for game_id in included
        for member in (
            (baseline_rows[game_id]["home_team"], baseline_rows[game_id]["away_team"])
            if kind == "handoff"
            else baseline_rows[game_id]["product_ids"]
        )
    }
    if set(result) != expected_keys:
        raise ValueError(f"acceptance {kind} population is not complete")
    return result


def _validate_population_subset(value, *, candidates, fields, kind, label):
    if type(value) is not list:
        raise ValueError(f"acceptance {label} population must be a list")
    member_field = "team_id" if kind == "handoff" else "product_id"
    result = {}
    ordered = []
    for raw in value:
        item = _mapping(raw, f"acceptance {label} identity")
        _closed(item, fields, f"acceptance {label} identity")
        key = (item.get("game_id"), item.get(member_field))
        if key in result or candidates.get(key) != item:
            raise ValueError(f"acceptance {label} is not a replay-bound subset")
        result[key] = dict(item)
        ordered.append(dict(item))
    if ordered != sorted(
        ordered,
        key=lambda item: (item["game_date"], item["game_id"], item[member_field]),
    ):
        raise ValueError(f"acceptance {label} population is not chronological")
    return result


def _validate_handoff_phase_contract(
    phase, denominators, exclusions, floor, metrics, gates, *, phase_name,
    bootstrap, cohort, candidate_root, baseline_root, official_game_dates,
):
    populations = _mapping(
        phase["population_identities"], "handoff population identities"
    )
    _closed(
        populations,
        frozenset({"candidate_rows", "early_exit_rows", "excluded_rows"}),
        "handoff population identities",
    )
    candidate_population = _validate_phase_population_identities(
        populations["candidate_rows"],
        fields=_HANDOFF_POPULATION_IDENTITY_FIELDS,
        kind="handoff",
        phase_name=phase_name,
        cohort=cohort,
        candidate_root=candidate_root,
        baseline_root=baseline_root,
        official_game_dates=official_game_dates,
    )
    early_population = _validate_population_subset(
        populations["early_exit_rows"],
        candidates=candidate_population,
        fields=_HANDOFF_POPULATION_IDENTITY_FIELDS,
        kind="handoff",
        label="handoff early-exit",
    )
    excluded_population = _validate_population_subset(
        populations["excluded_rows"],
        candidates=candidate_population,
        fields=_HANDOFF_POPULATION_IDENTITY_FIELDS,
        kind="handoff",
        label="handoff excluded",
    )
    if (
        set(early_population).intersection(excluded_population)
        or set(early_population) | set(excluded_population)
        != set(candidate_population)
    ):
        raise ValueError("acceptance handoff population partition is incomplete")
    _closed(
        denominators,
        frozenset({
            "candidate_rows", "early_exit_games", "early_exit_rows",
            "represented_teams",
        }),
        "handoff denominators",
    )
    candidates = _nonnegative_int(denominators["candidate_rows"], "handoff candidates")
    games = _nonnegative_int(denominators["early_exit_games"], "handoff games")
    rows = _nonnegative_int(denominators["early_exit_rows"], "handoff rows")
    teams = _nonnegative_int(denominators["represented_teams"], "handoff teams")
    derived_games = len({key[0] for key in early_population})
    derived_teams = len({key[1] for key in early_population})
    if (
        candidates != len(candidate_population)
        or rows != len(early_population)
        or games != derived_games
        or teams != derived_teams
    ):
        raise ValueError("acceptance handoff denominators are inconsistent")
    _closed(
        exclusions,
        frozenset({"not_early_exit_or_missing_bridge_label"}),
        "handoff exclusions",
    )
    _validate_reason_counts(exclusions, "handoff exclusions")
    if (
        exclusions["not_early_exit_or_missing_bridge_label"]
        != len(excluded_population)
        or rows + sum(exclusions.values()) != candidates
    ):
        raise ValueError("acceptance handoff exclusion counts are inconsistent")
    expected_floor = (
        {"minimum_games": 40, "minimum_rows": None, "minimum_teams": 5}
        if phase_name == "initial_validation"
        else {"minimum_games": None, "minimum_rows": 20, "minimum_teams": 1}
    )
    _closed(floor, frozenset({"passed", *expected_floor}), "handoff floor gate")
    floor_passed = (
        (expected_floor["minimum_games"] is None or games >= expected_floor["minimum_games"])
        and (expected_floor["minimum_rows"] is None or rows >= expected_floor["minimum_rows"])
        and teams >= expected_floor["minimum_teams"]
    )
    if any(floor[name] != value for name, value in expected_floor.items()) or floor["passed"] is not floor_passed:
        raise ValueError("acceptance handoff floor decision is inconsistent")
    delta = _validate_loss_metric(
        metrics["bridge_mae_delta"],
        bootstrap=bootstrap,
        label="bridge_mae_delta",
        expected_row_count=rows,
        expected_game_count=games,
    )
    coverage = _optional_finite(metrics["q90_coverage"], "handoff q90 coverage")
    if coverage is not None and not 0.0 <= coverage <= 1.0:
        raise ValueError("acceptance handoff coverage is outside [0, 1]")
    pinball = _mapping(metrics["q90_pinball"], "handoff q90 pinball")
    _closed(pinball, frozenset({"baseline", "candidate"}), "handoff q90 pinball")
    baseline_pinball = _optional_finite(pinball["baseline"], "handoff baseline pinball")
    candidate_pinball = _optional_finite(pinball["candidate"], "handoff candidate pinball")
    if (
        (coverage is None) is (rows > 0)
        or (baseline_pinball is None) is (rows > 0)
        or (candidate_pinball is None) is (rows > 0)
    ):
        raise ValueError("acceptance handoff metric denominator is inconsistent")
    if any(
        value is not None and value < 0.0
        for value in (baseline_pinball, candidate_pinball)
    ):
        raise ValueError("acceptance handoff pinball loss is invalid")
    expected_gates = {
        "bridge_mae_nonregression": _comparison_gate_result(delta, strict=False),
        "bridge_mae_upper_delta": _interval_gate_result(delta, maximum=0.10),
        "q90_coverage": {
            "passed": None if coverage is None else 0.85 <= coverage <= 0.95,
            "minimum": 0.85,
            "maximum": 0.95,
        },
        "q90_pinball_improvement": {
            "passed": (
                None if baseline_pinball is None or candidate_pinball is None
                else candidate_pinball < baseline_pinball
            )
        },
    }
    _require_gate_results(gates, expected_gates, floor_passed=floor_passed)


def _validate_conversion_phase_contract(
    phase, denominators, exclusions, floor, metrics, gates, *, phase_name,
    bootstrap, cohort, candidate_root, baseline_root, official_game_dates,
):
    populations = _mapping(
        phase["population_identities"], "conversion population identities"
    )
    population_names = frozenset({
        "candidate_products", "active_non_push", "inactive_push_or_missing",
        "complete_active_baseline", "baseline_priority_ineligible",
        "retained", "rejected",
    })
    _closed(populations, population_names, "conversion population identities")
    candidate_population = _validate_phase_population_identities(
        populations["candidate_products"],
        fields=_CONVERSION_POPULATION_IDENTITY_FIELDS,
        kind="conversion",
        phase_name=phase_name,
        cohort=cohort,
        candidate_root=candidate_root,
        baseline_root=baseline_root,
        official_game_dates=official_game_dates,
    )
    partitions = {
        name: _validate_population_subset(
            populations[name],
            candidates=candidate_population,
            fields=_CONVERSION_POPULATION_IDENTITY_FIELDS,
            kind="conversion",
            label=f"conversion {name}",
        )
        for name in population_names - {"candidate_products"}
    }
    if (
        set(partitions["active_non_push"]).intersection(
            partitions["inactive_push_or_missing"]
        )
        or set(partitions["active_non_push"])
        | set(partitions["inactive_push_or_missing"])
        != set(candidate_population)
        or set(partitions["complete_active_baseline"]).intersection(
            partitions["baseline_priority_ineligible"]
        )
        or set(partitions["complete_active_baseline"])
        | set(partitions["baseline_priority_ineligible"])
        != set(partitions["active_non_push"])
        or set(partitions["retained"]).intersection(partitions["rejected"])
        or set(partitions["retained"]) | set(partitions["rejected"])
        != set(partitions["complete_active_baseline"])
    ):
        raise ValueError("acceptance conversion population partition is incomplete")
    _closed(
        denominators,
        frozenset({
            "candidate_products", "active_non_push", "complete_active_baseline",
            "complete_active_games", "retained", "retained_games", "rejected",
        }),
        "conversion denominators",
    )
    counts = {name: _nonnegative_int(value, f"conversion {name}") for name, value in denominators.items()}
    derived = {
        "candidate_products": len(candidate_population),
        "active_non_push": len(partitions["active_non_push"]),
        "complete_active_baseline": len(partitions["complete_active_baseline"]),
        "complete_active_games": len({
            key[0] for key in partitions["complete_active_baseline"]
        }),
        "retained": len(partitions["retained"]),
        "retained_games": len({key[0] for key in partitions["retained"]}),
        "rejected": len(partitions["rejected"]),
    }
    if counts != derived:
        raise ValueError("acceptance conversion denominators are not replay-derived")
    if any(
        item["baseline_brier_sha256"] is None
        or item["candidate_brier_sha256"] is None
        for item in partitions["active_non_push"].values()
    ):
        raise ValueError("acceptance conversion active population lacks Brier evidence")
    _closed(
        exclusions,
        frozenset({"inactive_push_or_missing", "baseline_priority_ineligible"}),
        "conversion exclusion reasons",
    )
    for value in exclusions.values():
        _nonnegative_int(value, "conversion exclusion count")
    if (
        exclusions["inactive_push_or_missing"]
        != len(partitions["inactive_push_or_missing"])
        or exclusions["baseline_priority_ineligible"]
        != len(partitions["baseline_priority_ineligible"])
    ):
        raise ValueError("acceptance conversion exclusion counts are inconsistent")
    minimum = 60 if phase_name == "initial_validation" else 30
    _closed(floor, frozenset({"passed", "minimum_products"}), "conversion floor gate")
    floor_passed = counts["active_non_push"] >= minimum
    if floor["minimum_products"] != minimum or floor["passed"] is not floor_passed:
        raise ValueError("acceptance conversion floor decision is inconsistent")
    retention = _optional_finite(metrics["retention"], "conversion retention")
    expected_retention = (
        counts["retained"] / counts["complete_active_baseline"]
        if counts["complete_active_baseline"] else None
    )
    if retention != expected_retention:
        raise ValueError("acceptance conversion retention is inconsistent")
    baseline = _optional_finite(metrics["complete_baseline_brier"], "complete baseline Brier")
    retained = _optional_finite(metrics["retained_brier"], "retained Brier")
    rejected = _optional_finite(metrics["rejected_brier"], "rejected Brier")
    for label, value, population in (
        ("complete baseline", baseline, counts["complete_active_baseline"]),
        ("retained", retained, counts["retained"]),
        ("rejected", rejected, counts["rejected"]),
    ):
        if (value is None) is (population > 0):
            raise ValueError(f"acceptance {label} Brier denominator is inconsistent")
        if value is not None and not 0.0 <= value <= 1.0:
            raise ValueError(f"acceptance {label} Brier is outside [0, 1]")
    overlap = _nonnegative_int(metrics["overlap_games"], "conversion overlap games")
    if overlap != counts["retained_games"]:
        raise ValueError("conversion overlap denominator is invalid")
    selective = metrics["selective_brier_delta"]
    if (selective is None) is (
        counts["complete_active_baseline"] > 0 and counts["retained"] > 0
    ):
        raise ValueError("selective Brier denominator is inconsistent")
    if selective is not None:
        selective = _mapping(selective, "selective Brier delta")
        _closed(selective, frozenset({"delta", "interval"}), "selective Brier delta")
        delta = _finite_metric(selective["delta"], "selective Brier delta")
        interval = _validate_interval(
            selective["interval"],
            bootstrap=bootstrap,
            label="selective Brier",
            selective_counts={
                "game_count": counts["complete_active_games"],
                "retained_game_count": counts["retained_games"],
                "complete_row_count": counts["complete_active_baseline"],
                "retained_row_count": counts["retained"],
            },
        )
        if interval["point_estimate"] != delta:
            raise ValueError("selective Brier interval point estimate mismatch")
        if not math.isclose(
            delta, retained - baseline, rel_tol=0.0, abs_tol=1e-12
        ):
            raise ValueError("selective Brier delta is inconsistent")
    partition = _mapping(gates["retention_partition"], "conversion retention partition gate")
    _closed(partition, frozenset({"passed", "invalid_boolean_rows"}), "conversion retention partition gate")
    invalid = _nonnegative_int(partition["invalid_boolean_rows"], "invalid retention rows")
    expected_gates = {
        "retention_partition": {
            "passed": invalid == 0,
            "invalid_boolean_rows": invalid,
        },
        "retention": _bounded_gate_result(retention, minimum=0.60),
        "retained_brier_improvement": {
            "passed": None if retained is None or baseline is None else retained < baseline
        },
        "selective_brier_upper_delta": _interval_gate_result(
            selective, maximum=0.01
        ),
        "rejected_brier_worse": {
            "passed": None if rejected is None or retained is None else rejected > retained
        },
    }
    _require_gate_results(gates, expected_gates, floor_passed=floor_passed)


def _validate_loss_metric(
    value, *, bootstrap, label, expected_row_count, expected_game_count
):
    if value is None:
        if expected_row_count:
            raise ValueError(f"acceptance {label} is missing for nonempty rows")
        return None
    metric = _mapping(value, f"acceptance {label}")
    _closed(metric, frozenset({"baseline", "candidate", "delta", "interval"}), f"acceptance {label}")
    baseline = _finite_metric(metric["baseline"], f"{label} baseline")
    candidate = _finite_metric(metric["candidate"], f"{label} candidate")
    delta = _finite_metric(metric["delta"], f"{label} delta")
    if not math.isclose(delta, candidate - baseline, rel_tol=0.0, abs_tol=1e-12):
        raise ValueError(f"acceptance {label} delta is inconsistent")
    interval = _validate_interval(
        metric["interval"],
        bootstrap=bootstrap,
        label=label,
        expected_row_count=expected_row_count,
        expected_game_count=expected_game_count,
    )
    if not math.isclose(interval["point_estimate"], delta, rel_tol=0.0, abs_tol=1e-12):
        raise ValueError(f"acceptance {label} interval point estimate mismatch")
    return metric


def _validate_interval(
    value,
    *,
    bootstrap,
    label,
    expected_row_count=None,
    expected_game_count=None,
    selective_counts=None,
):
    interval = _mapping(value, f"acceptance {label} interval")
    fields = {
        "point_estimate", "lower", "upper", "confidence_level", "interval",
        "resamples", "seed", "resampling_unit",
    }
    if selective_counts is None:
        expected_fields = fields | {"game_count", "row_count"}
    else:
        expected_fields = fields | {
            "effective_resamples", "attempted_resamples",
            "discarded_empty_retained", "maximum_attempts", "sampling_design",
            "game_count", "retained_game_count", "complete_row_count",
            "retained_row_count",
        }
    _closed(interval, frozenset(expected_fields), f"acceptance {label} interval")
    if (
        interval["resamples"] != bootstrap["resamples"]
        or interval["seed"] != bootstrap["seed"]
        or interval["confidence_level"] != 0.95
        or interval["interval"] != "two_sided_percentile"
        or interval["resampling_unit"] != "game"
    ):
        raise ValueError(f"acceptance {label} bootstrap interval is invalid")
    lower = _finite_metric(interval["lower"], f"{label} lower")
    upper = _finite_metric(interval["upper"], f"{label} upper")
    _finite_metric(interval["point_estimate"], f"{label} point estimate")
    if lower > upper:
        raise ValueError(f"acceptance {label} interval is inverted")
    if selective_counts is None:
        if (
            interval["row_count"] != expected_row_count
            or interval["game_count"] != expected_game_count
        ):
            raise ValueError(f"acceptance {label} interval denominator mismatch")
    else:
        for name in (
            "effective_resamples", "attempted_resamples",
            "discarded_empty_retained", "maximum_attempts", "game_count",
            "retained_game_count", "complete_row_count", "retained_row_count",
        ):
            _nonnegative_int(interval[name], f"acceptance {label} {name}")
        if (
            interval["effective_resamples"] != 2000
            or interval["attempted_resamples"]
            != interval["effective_resamples"]
            + interval["discarded_empty_retained"]
            or interval["maximum_attempts"] != bootstrap["resamples"] * 20
            or not (
                0 <= interval["discarded_empty_retained"]
                and interval["attempted_resamples"] <= interval["maximum_attempts"]
            )
            or interval["sampling_design"]
            != "paired_game_cluster_discard_empty_retained"
            or any(interval[name] != count for name, count in selective_counts.items())
        ):
            raise ValueError(f"acceptance {label} selective interval is invalid")
    return interval


def _require_gate_results(gates, expected, *, floor_passed):
    for name, expected_gate in expected.items():
        required = dict(expected_gate)
        if not floor_passed:
            required["passed"] = None
        _validate_exact_gate(gates[name], required, f"acceptance {name} gate")


def _validate_exact_gate(value, expected, label):
    gate = _mapping(value, label)
    _closed(gate, frozenset(expected), label)
    if gate != expected:
        raise ValueError(f"{label} is inconsistent")


def _bounded_gate_result(value, *, minimum=None, maximum=None, absolute=False):
    if value is None:
        return {"passed": None, "minimum": minimum, "maximum": maximum}
    tested = abs(value) if absolute else value
    return {
        "passed": (
            (minimum is None or tested >= minimum)
            and (maximum is None or tested <= maximum)
        ),
        "minimum": minimum,
        "maximum": maximum,
        "actual": value,
    }


def _comparison_gate_result(metric, *, strict):
    if metric is None:
        return {"passed": None}
    delta = metric["delta"]
    return {"passed": delta < 0 if strict else delta <= 0, "actual": delta}


def _interval_gate_result(metric, *, maximum):
    if metric is None:
        return {"passed": None, "maximum": maximum}
    upper = metric["interval"]["upper"]
    return {"passed": upper <= maximum, "maximum": maximum, "actual": upper}


def _optional_finite(value, label):
    return None if value is None else _finite_metric(value, label)


def _nonnegative_int(value, label):
    if type(value) is not int or isinstance(value, bool) or value < 0:
        raise ValueError(f"{label} must be a nonnegative integer")
    return value


def _validate_reason_counts(value, label):
    reasons = _mapping(value, label)
    for reason, count in reasons.items():
        if type(reason) is not str or not reason:
            raise ValueError(f"{label} reason is invalid")
        _nonnegative_int(count, label)


def _validate_metric_intervals(metrics, bootstrap):
    def visit(value):
        if isinstance(value, Mapping):
            if set(value) >= {
                "point_estimate", "lower", "upper", "confidence_level",
                "interval", "resamples", "seed", "resampling_unit",
            }:
                if (
                    value["resamples"] != bootstrap["resamples"]
                    or value["seed"] != bootstrap["seed"]
                    or value["confidence_level"] != 0.95
                    or value["interval"] != "two_sided_percentile"
                    or value["resampling_unit"] != "game"
                ):
                    raise ValueError("acceptance metric bootstrap interval is invalid")
                for field in ("point_estimate", "lower", "upper"):
                    _finite_metric(value[field], f"acceptance interval {field}")
                if value["lower"] > value["upper"]:
                    raise ValueError("acceptance metric interval is inverted")
            for nested in value.values():
                visit(nested)
        elif isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
            for nested in value:
                visit(nested)

    visit(metrics)


def validate_approval_manifest(
    snapshot: Mapping[str, Any] | bytes,
    *,
    acceptance_sha256: str,
    acceptance_created_at: datetime | str,
    scheduled_first_pitch: datetime | str | None = None,
    max_age_days: int | None = None,
) -> dict[str, Any]:
    """Validate separate explicit user approval naming an acceptance hash."""

    approval = _snapshot(snapshot, "approval manifest")
    _closed(approval, _APPROVAL_FIELDS, "approval manifest")
    if approval["schema_version"] != APPROVAL_SCHEMA:
        raise ValueError("approval schema_version is invalid")
    _verify_checksum(approval, "approval manifest")
    created_at = _aware_datetime(approval["created_at"], "approval created_at")
    accepted_at = _aware_datetime(
        acceptance_created_at, "acceptance created_at"
    )
    _validate_age(
        created_at,
        scheduled_first_pitch=scheduled_first_pitch,
        max_age_days=max_age_days,
        label="approval manifest",
    )
    if created_at < accepted_at:
        raise ValueError("approval manifest cannot predate acceptance")
    expected_acceptance = _hash(
        acceptance_sha256, "approval expected acceptance_sha256"
    )
    actual_acceptance = _hash(
        approval["acceptance_sha256"], "approval acceptance_sha256"
    )
    if actual_acceptance != expected_acceptance:
        raise ValueError("approval acceptance_sha256 does not match acceptance")
    raw_components = approval["approved_components"]
    if type(raw_components) is not list or raw_components != ["first_five"]:
        raise ValueError("approval approved_components is invalid")
    if approval["approved_by"] != "explicit-user-approval":
        raise ValueError("approval approved_by is invalid")
    return approval


def resolve_calibration_lifecycle(
    *,
    acceptance: Mapping[str, Any] | bytes | None,
    approval: Mapping[str, Any] | bytes | None,
    expected: Mapping[str, Any],
    promotion_eligible: Mapping[str, bool] | None = None,
    scheduled_first_pitch: datetime | str | None = None,
    max_age_days: int | None = None,
) -> dict[str, Any]:
    """Derive component lifecycle states; caller input cannot request a state."""

    expected_value = validate_expected_lineage_shape(expected)
    accepted = None
    if acceptance is not None:
        accepted = validate_acceptance_manifest(
            acceptance,
            expected=expected_value,
            scheduled_first_pitch=scheduled_first_pitch,
            max_age_days=max_age_days,
        )
    approved = None
    if approval is not None:
        if accepted is None:
            raise ValueError("approval manifest requires an acceptance manifest")
        approved = validate_approval_manifest(
            approval,
            acceptance_sha256=accepted["sha256"],
            acceptance_created_at=accepted["created_at"],
            scheduled_first_pitch=scheduled_first_pitch,
            max_age_days=max_age_days,
        )
    promotion = {name: False for name in COMPONENTS}
    if promotion_eligible is not None:
        supplied = _mapping(promotion_eligible, "promotion eligibility")
        unknown = set(supplied) - set(COMPONENTS)
        if unknown:
            raise ValueError("promotion eligibility contains unknown components")
        for name, value in supplied.items():
            if type(value) is not bool:
                raise ValueError("promotion eligibility values must be boolean")
            promotion[name] = value

    states = {name: "legacy_uncalibrated" for name in COMPONENTS}
    if accepted is not None:
        for name in COMPONENTS:
            if accepted["decisions"][name]["status"] == "passed":
                states[name] = "replay_accepted"
    if approved is not None:
        for name in approved["approved_components"]:
            if states[name] != "replay_accepted":
                raise ValueError(f"approval {name} is not replay accepted")
            states[name] = "shadow_monitoring"
    for name in COMPONENTS:
        if promotion[name]:
            if states[name] != "shadow_monitoring":
                raise ValueError(f"promotion {name} is not in shadow monitoring")
            states[name] = "promotion_eligible"

    return {
        "schema_version": "v2-calibration-lifecycle-proof.v1",
        "states": states,
        "combined_replay_decision": (
            "deferred"
            if accepted is None
            else accepted["decisions"]["combined"]["status"]
        ),
        "acceptance_sha256": None if accepted is None else accepted["sha256"],
        "approval_sha256": None if approved is None else approved["sha256"],
        "acceptance_manifest": deepcopy(accepted),
        "approval_manifest": deepcopy(approved),
        "expected_lineage": deepcopy(expected_value),
        "promotion_eligible": promotion,
    }


def validate_lifecycle_proof(
    value: Mapping[str, Any],
    *,
    expected: Mapping[str, Any],
    scheduled_first_pitch: datetime | str | None = None,
    max_age_days: int | None = None,
) -> dict[str, Any]:
    """Re-derive a serialized lifecycle proof and reject requested-state forgery."""

    if scheduled_first_pitch is None:
        raise ValueError(
            "lifecycle validation requires authoritative temporal policy"
        )
    _validate_max_age_days(max_age_days, required=True)

    proof = _mapping(value, "calibration lifecycle proof")
    _closed(proof, _LIFECYCLE_FIELDS, "calibration lifecycle proof")
    if proof["schema_version"] != "v2-calibration-lifecycle-proof.v1":
        raise ValueError("calibration lifecycle proof schema_version is invalid")
    embedded_expected = validate_expected_lineage_shape(
        proof["expected_lineage"]
    )
    authoritative_expected = validate_expected_lineage_shape(expected)
    _require_current_expected_lineage(
        embedded_expected, authoritative_expected
    )
    promotion = _mapping(proof["promotion_eligible"], "promotion eligibility")
    _closed(promotion, frozenset(COMPONENTS), "promotion eligibility")
    # Promotion is owned by the external 100-game policy and is never accepted
    # merely from a serialized live context.
    if any(value is not False for value in promotion.values()):
        raise ValueError("serialized promotion eligibility is not authoritative")
    derived = resolve_calibration_lifecycle(
        acceptance=proof["acceptance_manifest"],
        approval=proof["approval_manifest"],
        expected=authoritative_expected,
        promotion_eligible=promotion,
        scheduled_first_pitch=scheduled_first_pitch,
        max_age_days=max_age_days,
    )
    if proof != derived:
        raise ValueError("calibration lifecycle proof does not match its manifests")
    return derived


def normalize_live_game_artifact(
    value: Mapping[str, Any],
    *,
    expected_lineage: Mapping[str, Any] | None = None,
    max_age_days: int | None = None,
) -> dict[str, Any]:
    """Normalize v1/v2 live games while retaining the source schema."""

    artifact = _mapping(value, "live game artifact")
    schema = artifact.get("schema_version")
    if schema not in LIVE_GAME_SCHEMAS:
        raise ValueError("live game schema_version is unsupported")
    if schema == "v2-live-game.v2":
        artifact = _mapping(
            _json_value(artifact, "v2 live game"), "v2 live game"
        )
        _validate_v2_game(
            artifact,
            expected_lineage=expected_lineage,
            max_age_days=max_age_days,
        )
    return {**artifact, "source_schema_version": schema}


def normalize_live_slate_artifact(value: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize v1/v2 live slates while retaining the source schema."""

    slate = _mapping(value, "live slate artifact")
    schema = slate.get("schema_version")
    if schema not in LIVE_SLATE_SCHEMAS:
        raise ValueError("live slate schema_version is unsupported")
    if schema == "v2-live-slate.v2":
        slate = _mapping(
            _json_value(slate, "v2 live slate"), "v2 live slate"
        )
        persisted = dict(slate)
        persisted.pop("slate_path", None)
        _closed(persisted, _V2_SLATE_FIELDS, "v2 live slate")
        _verify_live_checksum(persisted, "slate_hash", "v2 live slate")
        game_date = _iso_date(persisted["game_date"], "v2 live slate game_date")
        if persisted["mode"] not in {"prospective", "replay"}:
            raise ValueError("v2 live slate mode is invalid")
        artifact_root = _text(
            persisted["artifact_root"], "v2 live slate artifact_root"
        )
        root_path = Path(artifact_root)
        if not root_path.is_absolute() or str(root_path) != artifact_root:
            raise ValueError("v2 live slate artifact_root must be canonical absolute")
        _mapping(persisted["shadow"], "v2 live slate shadow")
        rows = _mapping(persisted["games"], "v2 live slate games")
        counts = _mapping(persisted["counts"], "v2 live slate counts")
        _closed(
            counts,
            frozenset({"projected", "blocked", "market_partial"}),
            "v2 live slate counts",
        )
        for name in ("projected", "blocked", "market_partial"):
            if (
                type(counts[name]) is not int
                or counts[name] < 0
                or type(persisted[name]) is not int
            ):
                raise ValueError(f"v2 live slate {name} must be a nonnegative integer")
            if persisted[name] != counts[name]:
                raise ValueError(f"v2 live slate {name} count is inconsistent")
        projected = blocked = market_partial = 0
        for key, row in rows.items():
            _text(key, "v2 live slate game key")
            bound = _mapping(row, f"v2 live slate game {key}")
            status = bound.get("status")
            if status == "projected":
                _closed(
                    bound,
                    _V2_SLATE_PROJECTED_ROW_FIELDS,
                    f"v2 live slate game {key}",
                )
                projected += 1
                if type(bound.get("prospective_eligible")) is not bool:
                    raise ValueError("v2 slate game prospective_eligible is invalid")
                _mapping(bound.get("data_quality"), "v2 slate game data_quality")
                if (
                    type(bound.get("market_status")) is not str
                    or bound["market_status"]
                    not in {"available", "partial", "unavailable"}
                ):
                    raise ValueError("v2 slate game market status is invalid")
                if bound["market_status"] != "available":
                    market_partial += 1
            elif status == "blocked":
                blocked += 1
                _closed(
                    bound,
                    _V2_SLATE_BLOCKED_ROW_FIELDS,
                    f"v2 live slate game {key}",
                )
                if (
                    type(bound.get("market_status")) is not str
                    or bound["market_status"] != "not_evaluated"
                ):
                    raise ValueError("v2 slate blocked game market status is invalid")
                if bound.get("prospective_eligible") is not False:
                    raise ValueError("v2 slate blocked game eligibility is invalid")
                _mapping(bound.get("error"), "v2 slate blocked game error")
            else:
                raise ValueError("v2 slate game status is invalid")
            if bound.get("game_id") != key:
                raise ValueError("v2 slate game key and game_id do not match")
            _mapping(bound.get("shadow"), "v2 slate game shadow")
            artifact_path = _text(
                bound.get("artifact_path"), "v2 slate artifact_path"
            )
            expected_path = root_path / game_date / f"{key}.json"
            if Path(artifact_path) != expected_path or str(expected_path) != artifact_path:
                raise ValueError("v2 slate game artifact path binding is invalid")
            if bound.get("artifact_schema_version") != "v2-live-game.v2":
                raise ValueError("v2 slate game schema binding is invalid")
            _hash(bound.get("artifact_hash"), "v2 slate artifact hash binding")
            if status == "projected":
                _hash(bound.get("baseball_hash"), "v2 slate baseball_hash")
                _hash(bound.get("draw_hash"), "v2 slate draw_hash")
        if (projected, blocked, market_partial) != (
            counts["projected"],
            counts["blocked"],
            counts["market_partial"],
        ):
            raise ValueError("v2 live slate game rows do not match counts")
    return {**slate, "source_schema_version": schema}


def compact_lifecycle(
    proof: Mapping[str, Any],
    *,
    expected: Mapping[str, Any],
    scheduled_first_pitch: datetime | str | None = None,
    max_age_days: int | None = None,
) -> dict[str, Any]:
    """Return the exact audit projection stored in each v2 game artifact."""

    validated = validate_lifecycle_proof(
        proof,
        expected=expected,
        scheduled_first_pitch=scheduled_first_pitch,
        max_age_days=max_age_days,
    )
    return {
        "schema_version": "v2-calibration-lifecycle.v1",
        "states": deepcopy(validated["states"]),
        "combined_replay_decision": validated["combined_replay_decision"],
    }


def lifecycle_allows_first_five_shadow(
    value: Mapping[str, Any] | None,
    *,
    expected: Mapping[str, Any],
    scheduled_first_pitch: datetime | str | None = None,
    max_age_days: int | None = None,
) -> bool:
    if value is None:
        return False
    return (
        validate_lifecycle_proof(
            value,
            expected=expected,
            scheduled_first_pitch=scheduled_first_pitch,
            max_age_days=max_age_days,
        )["states"]["first_five"]
        in {"shadow_monitoring", "promotion_eligible"}
    )


def _validate_v2_game(
    artifact: Mapping[str, Any],
    *,
    expected_lineage: Mapping[str, Any] | None,
    max_age_days: int | None,
) -> None:
    status = artifact.get("status")
    expected = _V2_GAME_FIELDS if status == "projected" else _V2_BLOCKED_GAME_FIELDS
    _closed(artifact, expected, "v2 live game")
    if status not in {"projected", "blocked"}:
        raise ValueError("v2 live game status is invalid")
    authoritative_expected = None
    if status == "projected":
        if expected_lineage is None:
            raise ValueError(
                "v2 projected game requires authoritative current expected lineage"
            )
        _validate_max_age_days(max_age_days, required=True)
        authoritative_expected = validate_expected_lineage_shape(
            expected_lineage
        )
    _text(artifact["game_id"], "v2 live game game_id")
    try:
        datetime.strptime(artifact["game_date"], "%Y-%m-%d")
    except (TypeError, ValueError) as error:
        raise ValueError("v2 live game game_date must be an ISO date") from error
    if artifact["mode"] not in {"prospective", "replay"}:
        raise ValueError("v2 live game mode is invalid")
    if status == "blocked":
        if artifact["scheduled_first_pitch"] is not None:
            _aware_datetime(
                artifact["scheduled_first_pitch"],
                "v2 blocked game scheduled_first_pitch",
            )
        pitch = None
    else:
        pitch = _aware_datetime(
            artifact["scheduled_first_pitch"],
            "v2 live game scheduled_first_pitch",
        )
    provenance = _mapping(artifact["provenance"], "v2 live game provenance")
    provenance_fields = {
        "manifest_hash",
        "config_hash",
        "feature_schema_hash",
        "parameter_hash",
        "fitted_artifact_hash",
        "fitted_artifact_revision",
        "source_hashes",
        "source_timestamps",
    }
    if status == "projected":
        provenance_fields.add("fitted")
    _closed(
        provenance,
        frozenset(provenance_fields),
        "v2 live game provenance",
    )
    for field in (
        "manifest_hash",
        "config_hash",
        "feature_schema_hash",
        "parameter_hash",
        "fitted_artifact_hash",
        "fitted_artifact_revision",
    ):
        _hash(provenance[field], f"provenance {field}")
    config_hash = _hash(provenance.get("config_hash"), "provenance config_hash")
    source_hashes = _hash_list(
        provenance.get("source_hashes"), "provenance source_hashes"
    )
    if pitch is not None:
        if source_hashes != authoritative_expected["source_sha256"]:
            raise ValueError(
                "v2 provenance source hashes do not match current inputs"
            )
        _validate_evidence_timestamps(
            provenance.get("source_timestamps"),
            pitch,
            expected_source_hashes=authoritative_expected["source_sha256"],
        )
    elif provenance.get("source_timestamps") != {}:
        raise ValueError("v2 blocked game source_timestamps must be empty")
    lineage = _mapping(
        artifact["calibration_lineage"], "v2 calibration lineage"
    )
    _closed(lineage, _LINEAGE_FIELDS, "v2 calibration lineage")
    if lineage["schema_version"] != "v2-calibration-lineage.v1":
        raise ValueError("v2 calibration lineage schema_version is invalid")
    if _hash(lineage["config_sha256"], "lineage config_sha256") != config_hash:
        raise ValueError("v2 calibration lineage config hash mismatch")
    if _hash_list(lineage["source_sha256"], "lineage source_sha256") != source_hashes:
        raise ValueError("v2 calibration lineage source hashes are incomplete")
    artifacts = _mapping(
        lineage["artifact_sha256"], "lineage artifact_sha256"
    )
    _closed(artifacts, frozenset(COMPONENTS), "lineage artifact_sha256")
    for name in COMPONENTS:
        _optional_hash(artifacts[name], f"lineage {name} artifact_sha256")
    _optional_hash(lineage["acceptance_sha256"], "lineage acceptance_sha256")
    _optional_hash(lineage["approval_sha256"], "lineage approval_sha256")
    if status == "blocked":
        return
    lifecycle = _mapping(
        artifact["calibration_lifecycle"], "v2 calibration lifecycle"
    )
    _closed(lifecycle, _COMPACT_LIFECYCLE_FIELDS, "v2 calibration lifecycle")
    if lifecycle["schema_version"] != "v2-calibration-lifecycle.v1":
        raise ValueError("v2 calibration lifecycle schema_version is invalid")
    states = _mapping(lifecycle["states"], "v2 calibration lifecycle states")
    _closed(states, frozenset(COMPONENTS), "v2 calibration lifecycle states")
    if any(type(state) is not str or state not in LIFECYCLE_STATES for state in states.values()):
        raise ValueError("v2 calibration lifecycle state is invalid")
    if lifecycle["combined_replay_decision"] not in DECISION_STATUSES:
        raise ValueError("v2 combined replay decision is invalid")
    priority_context = _mapping(
        artifact["priority_context"], "v2 priority context"
    )
    proof = validate_lifecycle_proof(
        priority_context.get("calibration_lifecycle"),
        expected=expected_lineage,
        scheduled_first_pitch=pitch,
        max_age_days=max_age_days,
    )
    expected_lifecycle = {
        "schema_version": "v2-calibration-lifecycle.v1",
        "states": proof["states"],
        "combined_replay_decision": proof["combined_replay_decision"],
    }
    if lifecycle != expected_lifecycle:
        raise ValueError("v2 calibration lifecycle does not match its proof")
    if lineage["acceptance_sha256"] != proof["acceptance_sha256"]:
        raise ValueError("v2 calibration acceptance lineage mismatch")
    if lineage["approval_sha256"] != proof["approval_sha256"]:
        raise ValueError("v2 calibration approval lineage mismatch")
    if lineage["config_sha256"] != proof["expected_lineage"]["config_sha256"]:
        raise ValueError("v2 calibration proof config lineage mismatch")
    expected_artifacts = proof["expected_lineage"]["artifact_sha256"]
    for name in COMPONENTS:
        effective_hash = artifacts[name]
        if states[name] == "legacy_uncalibrated":
            if effective_hash is not None:
                raise ValueError(f"v2 {name} legacy lineage must be absent")
        elif effective_hash != expected_artifacts[name]:
            raise ValueError(f"v2 {name} effective artifact lineage mismatch")
    evidence = _mapping(
        artifact["calibration_evidence"], "v2 calibration evidence"
    )
    _closed(evidence, frozenset(COMPONENTS), "v2 calibration evidence")
    _validate_first_five_runtime(evidence["first_five"], artifacts["first_five"])
    handoff = _mapping(evidence["handoff"], "v2 handoff evidence")
    _closed(handoff, frozenset({"home", "away"}), "v2 handoff evidence")
    for side in ("home", "away"):
        _validate_handoff_runtime(
            handoff[side], artifacts["handoff"], pitch=pitch
        )
    from .run_conversion_support import (  # lazy to keep evaluator imports acyclic
        RunConversionSupportError,
        normalize_run_conversion_gate,
    )

    try:
        gate = normalize_run_conversion_gate(evidence["run_conversion"])
    except RunConversionSupportError as error:
        raise ValueError(f"v2 run-conversion evidence is invalid: {error}") from error
    if states["run_conversion"] == "legacy_uncalibrated" and gate["status"] != "artifact_unavailable":
        raise ValueError("v2 run-conversion evidence contradicts lifecycle")
    if states["run_conversion"] != "legacy_uncalibrated" and gate["status"] != "available":
        raise ValueError("v2 run-conversion evidence contradicts lifecycle")
    for field in (
        "baseball_hash",
        "baseball_input_hash",
        "draw_hash",
        "simulation_hash",
    ):
        _hash(artifact[field], f"v2 live game {field}")
    if artifact["simulation_hash"] != artifact["baseball_hash"]:
        raise ValueError("v2 live game simulation hash is inconsistent")
    actual_baseball_hash = _live_value_hash(artifact["baseball_projection"])
    if artifact["baseball_hash"] != actual_baseball_hash:
        raise ValueError("v2 live game baseball projection checksum mismatch")
    _mapping(artifact["diagnostics"], "v2 live game diagnostics")


def _validate_handoff_runtime(value: Any, artifact_hash: Any, *, pitch) -> None:
    runtime = _mapping(value, "v2 handoff runtime evidence")
    _closed(runtime, _HANDOFF_RUNTIME_FIELDS, "v2 handoff runtime evidence")
    if runtime["status"] != "calibrated":
        raise ValueError("v2 handoff runtime status is invalid")
    if _hash(runtime["artifact_sha256"], "v2 handoff artifact_sha256") != artifact_hash:
        raise ValueError("v2 handoff artifact hash mismatch")
    from .handoff_residual import HANDOFF_RUNTIME_PARAMETER_LIMITS

    mean = _number(runtime["residual_mean_delta_runs"], "handoff residual mean")
    sigma = _number(runtime["residual_sigma_delta"], "handoff residual sigma")
    tail = _number(
        runtime["residual_upper_tail_probability"], "handoff upper-tail probability"
    )
    increment = _number(
        runtime["residual_cluster_increment_runs"], "handoff cluster increment"
    )
    confidence = _number(runtime["confidence"], "handoff confidence")
    values = {
        "residual_mean_delta_runs": mean,
        "residual_sigma_delta": sigma,
        "residual_upper_tail_probability": tail,
        "residual_cluster_increment_runs": increment,
    }
    for name, numeric in values.items():
        lower, upper = HANDOFF_RUNTIME_PARAMETER_LIMITS[name]
        if not lower <= numeric <= upper:
            raise ValueError(f"handoff {name} is outside its runtime domain")
    if not 0.0 <= confidence <= 1.0:
        raise ValueError("handoff probabilities must be between zero and one")
    _validate_handoff_source_evidence(runtime["evidence"], pitch=pitch)


def _validate_handoff_source_evidence(value: Any, *, pitch: datetime) -> None:
    evidence = _mapping(value, "v2 handoff source evidence")
    expected = _HANDOFF_EVIDENCE_FIELDS
    source_backed = "team_id" in evidence
    if source_backed:
        expected = expected | {"team_id"}
    _closed(evidence, expected, "v2 handoff source evidence")

    completed = _count(evidence["completed_innings"], "handoff completed_innings")
    projected = _count(
        evidence["projected_handoff_inning"],
        "handoff projected_handoff_inning",
    )
    remaining = _number(
        evidence["expected_outs_remaining"],
        "handoff expected_outs_remaining",
    )
    mixture = _count(
        evidence["tier_mixture_inning"], "handoff tier_mixture_inning"
    )
    early = evidence["early_entry"]
    if not 0 <= completed <= 9:
        raise ValueError("handoff completed_innings is outside its domain")
    if not 1 <= projected <= 9 or mixture != max(5, projected):
        raise ValueError("handoff projected inning fields are inconsistent")
    if not 0.0 <= remaining <= 3.0:
        raise ValueError("handoff expected_outs_remaining is outside its domain")
    if type(early) is not bool or early != (projected < 5):
        raise ValueError("handoff early_entry is inconsistent")

    window_as_of = _handoff_datetime(
        evidence["window_as_of"], "handoff window_as_of"
    )
    if window_as_of != pitch:
        raise ValueError("handoff window_as_of must equal first pitch")
    _validate_handoff_window(
        evidence["workload_window"], pitch=pitch, days=3, label="workload"
    )
    _validate_handoff_window(
        evidence["inherited_runner_window"],
        pitch=pitch,
        days=30,
        label="inherited-runner",
    )

    source_as_of = _optional_handoff_datetime(
        evidence["source_as_of"], "handoff source_as_of"
    )
    role_as_of = _optional_handoff_datetime(
        evidence["season_role_quality_as_of"],
        "handoff season_role_quality_as_of",
    )
    if source_backed:
        _text(evidence["team_id"], "handoff team_id")
        if source_as_of is None or role_as_of is None:
            raise ValueError("source-backed handoff timestamps are incomplete")
        if source_as_of >= pitch or role_as_of != source_as_of:
            raise ValueError("source-backed handoff timestamps are inconsistent")
    elif source_as_of is not None or role_as_of is not None:
        raise ValueError("prior-only handoff source timestamps must be null")

    eligible_count = _count(
        evidence["eligible_bridge_relief_count"],
        "handoff eligible_bridge_relief_count",
    )
    if eligible_count > 100:
        raise ValueError("handoff eligible reliever count exceeds its domain")
    eligible_ids = evidence["eligible_player_ids"]
    if (
        type(eligible_ids) is not list
        or len(eligible_ids) != eligible_count
    ):
        raise ValueError("handoff eligible_player_ids are inconsistent")
    for player_id in eligible_ids:
        _text(player_id, "handoff eligible player_id")
    if len(set(eligible_ids)) != len(eligible_ids):
        raise ValueError("handoff eligible_player_ids are inconsistent")

    pair = evidence["candidate_pair"]
    if type(pair) is not list or len(pair) != 2:
        raise ValueError("handoff candidate_pair must contain two candidates")
    candidates = [
        _validate_handoff_candidate(candidate, pitch=pitch)
        for candidate in pair
    ]
    selected_ids = [
        candidate["player_id"]
        for candidate in candidates
        if not candidate["prior_only"]
    ]
    if len(selected_ids) != len(set(selected_ids)) or any(
        player_id not in eligible_ids for player_id in selected_ids
    ):
        raise ValueError("handoff candidate_pair player IDs are inconsistent")
    replacement = _number(
        evidence["replacement_quality_drop"],
        "handoff replacement_quality_drop",
    )
    sample = _count(
        evidence["inherited_runner_sample"], "handoff inherited_runner_sample"
    )
    observed = evidence["inherited_runner_fields_observed"]
    rate = _number(evidence["inherited_runner_rate"], "handoff inherited_runner_rate")
    prior_source = _text(
        evidence["inherited_runner_prior_source"],
        "handoff inherited_runner_prior_source",
    )
    if not 0.0 <= replacement <= 1.0 or not 0.0 <= rate <= 1.0:
        raise ValueError("handoff source evidence rate is outside its domain")
    if type(observed) is not bool:
        raise ValueError("handoff inherited_runner_fields_observed must be boolean")
    expected_observed = any(
        candidate["observed"]
        for candidate in candidates
        if not candidate["prior_only"]
    )
    expected_sample = sum(
        candidate["recent_entered"] or 0
        for candidate in candidates
        if not candidate["prior_only"] and candidate["observed"]
    )
    if observed != expected_observed or sample != expected_sample:
        raise ValueError("handoff inherited-runner summary is inconsistent")
    if prior_source not in {"training_league", "candidate_pair_shrunk"}:
        raise ValueError("handoff inherited_runner_prior_source is invalid")
    bridge_mean = _number(
        evidence["base_bridge_mean_runs"], "handoff base_bridge_mean_runs"
    )
    bridge_uncertainty = _probability(
        evidence["base_bridge_uncertainty"],
        "handoff base_bridge_uncertainty",
    )
    if not 0.0 <= bridge_mean <= 30.0:
        raise ValueError("handoff base_bridge_mean_runs is outside its domain")


def _validate_handoff_candidate(value: Any, *, pitch: datetime) -> dict[str, Any]:
    candidate = _mapping(value, "v2 handoff candidate evidence")
    _closed(candidate, _HANDOFF_CANDIDATE_FIELDS, "v2 handoff candidate evidence")
    prior_only = candidate["prior_only"]
    observed = candidate["inherited_runner_fields_observed"]
    if type(prior_only) is not bool or type(observed) is not bool:
        raise ValueError("handoff candidate flags must be boolean")
    quality = _probability(candidate["component_quality"], "handoff component_quality")
    availability = _probability(
        candidate["availability_probability"],
        "handoff availability_probability",
    )
    shrunk_rate = _probability(
        candidate["shrunk_inherited_runner_rate"],
        "handoff shrunk_inherited_runner_rate",
    )
    workload = _count(
        candidate["workload_pitches_previous_3_days"],
        "handoff workload pitches",
    )
    appearances = _count(
        candidate["inherited_runner_appearances_previous_30_days"],
        "handoff inherited-runner appearances",
    )
    if workload > 100_000_000 or appearances > 100:
        raise ValueError("handoff candidate count exceeds its domain")

    if prior_only:
        for field in (
            "player_id",
            "role",
            "tier",
            "average_entry_inning",
            "recent_entered_with_runners",
            "recent_inherited_runners_scored",
            "season_inherited_runners",
            "season_inherited_runners_scored",
            "window_as_of",
        ):
            if candidate[field] is not None:
                raise ValueError(f"prior-only handoff {field} must be null")
        if observed or candidate["inherited_runner_prior_source"] != "training_league":
            raise ValueError("prior-only handoff inherited-runner evidence is invalid")
        if workload != 0 or appearances != 0:
            raise ValueError("prior-only handoff counts must be zero")
        recent_entered = None
    else:
        player_id = _text(candidate["player_id"], "handoff candidate player_id")
        role = _text(candidate["role"], f"handoff candidate {player_id} role")
        tier = _text(candidate["tier"], f"handoff candidate {player_id} tier")
        if _HANDOFF_ROLE_TIERS.get(role) != tier:
            raise ValueError("handoff candidate role and tier are inconsistent")
        entry = _number(
            candidate["average_entry_inning"],
            "handoff candidate average_entry_inning",
        )
        if not 1.0 <= entry <= 9.0:
            raise ValueError("handoff candidate entry inning is outside its domain")
        if _handoff_datetime(candidate["window_as_of"], "handoff candidate window_as_of") != pitch:
            raise ValueError("handoff candidate window_as_of must equal first pitch")
        recent_entered = _optional_count(
            candidate["recent_entered_with_runners"],
            "handoff recent_entered_with_runners",
        )
        recent_scored = _optional_count(
            candidate["recent_inherited_runners_scored"],
            "handoff recent_inherited_runners_scored",
        )
        season_entered = _optional_count(
            candidate["season_inherited_runners"],
            "handoff season_inherited_runners",
        )
        season_scored = _optional_count(
            candidate["season_inherited_runners_scored"],
            "handoff season_inherited_runners_scored",
        )
        counts = (recent_entered, recent_scored, season_entered, season_scored)
        if observed:
            if any(item is None for item in counts):
                raise ValueError("observed handoff inherited-runner counts are incomplete")
            if recent_scored > recent_entered or season_scored > season_entered:
                raise ValueError("handoff inherited-runner counts are incoherent")
        elif any(item is not None for item in counts):
            raise ValueError("unobserved handoff inherited-runner counts must be null")
        if candidate["inherited_runner_prior_source"] not in {
            "season_to_date",
            "training_league_no_season_exposure",
            "training_league",
        }:
            raise ValueError("handoff candidate prior source is invalid")
    return {
        "player_id": candidate["player_id"],
        "prior_only": prior_only,
        "quality": quality,
        "availability": availability,
        "shrunk_rate": shrunk_rate,
        "observed": observed,
        "recent_entered": recent_entered,
    }


def _validate_handoff_window(value: Any, *, pitch, days, label) -> None:
    window = _mapping(value, f"handoff {label} window")
    _closed(window, _HANDOFF_WINDOW_FIELDS, f"handoff {label} window")
    try:
        start = date.fromisoformat(window["start"])
        end = date.fromisoformat(window["end"])
    except (TypeError, ValueError) as error:
        raise ValueError(f"handoff {label} window dates are invalid") from error
    if (
        start != pitch.date() - timedelta(days=days)
        or end != pitch.date() - timedelta(days=1)
        or _handoff_datetime(window["as_of"], f"handoff {label} window as_of")
        != pitch
    ):
        raise ValueError(f"handoff {label} window is inconsistent")


def _validate_first_five_runtime(value: Any, artifact_hash: Any) -> None:
    runtime = _mapping(value, "v2 first-five calibration evidence")
    status = runtime.get("status")
    if status == "legacy_uncalibrated":
        _closed(
            runtime,
            frozenset(
                {
                    "schema_version",
                    "status",
                    "artifact_sha256",
                    "effective_share",
                    "source_quality_reason",
                }
            ),
            "v2 first-five legacy evidence",
        )
        if runtime["artifact_sha256"] is not None or artifact_hash is not None:
            raise ValueError("v2 first-five legacy artifact hash is invalid")
        share = _number(runtime["effective_share"], "first-five effective_share")
        if share != 5.0 / 9.0:
            raise ValueError("legacy first-five effective_share is invalid")
        if runtime["source_quality_reason"] != "first_five_calibration_artifact_unavailable":
            raise ValueError("v2 first-five legacy reason is invalid")
    elif status == "calibrated":
        _closed(
            runtime,
            frozenset(
                {
                    "schema_version",
                    "status",
                    "artifact_sha256",
                    "effective_share",
                    "calibration_confidence",
                    "bootstrap_standard_error",
                    "source_quality_reason",
                }
            ),
            "v2 first-five calibrated evidence",
        )
        if _hash(runtime["artifact_sha256"], "first-five artifact_sha256") != artifact_hash:
            raise ValueError("v2 first-five artifact hash mismatch")
        shares = _mapping(runtime["effective_share"], "first-five effective_share")
        _closed(shares, frozenset({"home", "away"}), "first-five effective_share")
        for side in ("home", "away"):
            share = _number(shares[side], f"first-five {side} effective_share")
            if not 0.0 <= share <= 1.0:
                raise ValueError("first-five effective_share must be a probability")
        confidence = _number(
            runtime["calibration_confidence"], "first-five calibration_confidence"
        )
        if not 0.0 <= confidence <= 1.0:
            raise ValueError("first-five calibration_confidence must be a probability")
        if _number(runtime["bootstrap_standard_error"], "first-five bootstrap_standard_error") < 0:
            raise ValueError("first-five bootstrap_standard_error must be nonnegative")
        if runtime["source_quality_reason"] is not None:
            raise ValueError("calibrated first-five evidence cannot have a failure reason")
    else:
        raise ValueError("v2 first-five calibration status is invalid")
    if runtime.get("schema_version") != "first-five-calibration-runtime.v1":
        raise ValueError("v2 first-five runtime schema_version is invalid")


def _validate_evidence_timestamps(
    value: Any,
    pitch: datetime,
    *,
    expected_source_hashes: list[str],
) -> None:
    timestamps = _mapping(value, "v2 source_timestamps")
    _closed(
        timestamps,
        frozenset({"manifest", "sources", "snapshot", "components"}),
        "v2 source_timestamps",
    )
    manifest = _mapping(timestamps["manifest"], "v2 manifest timestamp")
    _closed(
        manifest,
        frozenset({"generated_at"}),
        "v2 manifest timestamp",
    )
    sources = _mapping(timestamps["sources"], "v2 source timestamps")
    if not sources:
        raise ValueError("v2 source timestamps must be nonempty")
    if sorted(sources) != expected_source_hashes:
        raise ValueError("v2 source timestamp hashes do not match current inputs")
    for source_hash, details in sources.items():
        _hash(source_hash, "v2 source timestamp hash")
        source = _mapping(details, f"v2 source timestamp {source_hash}")
        _closed(
            source,
            frozenset({"captured_at"}),
            f"v2 source timestamp {source_hash}",
        )

    def visit(item: Any, path: str) -> None:
        if isinstance(item, Mapping):
            for key, nested in item.items():
                if type(key) is not str:
                    raise ValueError("v2 evidence timestamp keys must be strings")
                visit(nested, f"{path}.{key}")
        elif isinstance(item, Sequence) and not isinstance(item, (str, bytes, bytearray)):
            for index, nested in enumerate(item):
                visit(nested, f"{path}[{index}]")
        elif item is not None:
            timestamp = _aware_datetime(item, path)
            if timestamp >= pitch:
                raise ValueError("v2 evidence timestamp must be before first pitch")

    visit(timestamps, "source_timestamps")


def validate_expected_lineage_shape(
    value: Mapping[str, Any],
) -> dict[str, Any]:
    """Validate and normalize the closed expected-lineage schema."""

    expected = _mapping(value, "expected lineage")
    _closed(expected, _EXPECTED_FIELDS, "expected lineage")
    artifacts = _mapping(expected["artifact_sha256"], "expected artifact_sha256")
    _closed(artifacts, frozenset(COMPONENTS), "expected artifact_sha256")
    normalized_artifacts = {
        name: _optional_hash(artifacts[name], f"expected {name} artifact_sha256")
        for name in COMPONENTS
    }
    return {
        "artifact_sha256": normalized_artifacts,
        "source_sha256": _hash_list(
            expected["source_sha256"], "expected source_sha256"
        ),
        "official_result_sha256": _hash_list_allow_empty(
            expected["official_result_sha256"],
            "expected official_result_sha256",
        ),
        "config_sha256": _hash(expected["config_sha256"], "expected config_sha256"),
        "baseline_sha256": _hash(expected["baseline_sha256"], "expected baseline_sha256"),
        "cohort_sha256": _hash(expected["cohort_sha256"], "expected cohort_sha256"),
        "compiler_commit": _commit_hash(expected["compiler_commit"], "expected compiler_commit"),
        "simulator_commit": _commit_hash(expected["simulator_commit"], "expected simulator_commit"),
        "model_revision": _text(expected["model_revision"], "expected model_revision"),
        "evaluator_schema_version": _text(
            expected["evaluator_schema_version"], "expected evaluator_schema_version"
        ),
        "implementation_revision": _commit_hash(
            expected["implementation_revision"],
            "expected implementation_revision",
        ),
    }


def _require_current_expected_lineage(embedded, authoritative):
    for field in (
        "config_sha256",
        "baseline_sha256",
        "cohort_sha256",
        "compiler_commit",
        "simulator_commit",
        "model_revision",
        "evaluator_schema_version",
        "implementation_revision",
    ):
        if embedded[field] != authoritative[field]:
            raise ValueError(
                f"lifecycle expected {field} does not match current inputs"
            )
    for name in COMPONENTS:
        if (
            embedded["artifact_sha256"][name]
            != authoritative["artifact_sha256"][name]
        ):
            raise ValueError(
                f"lifecycle expected {name} artifact_sha256 does not match current inputs"
            )
    if embedded["source_sha256"] != authoritative["source_sha256"]:
        raise ValueError(
            "lifecycle expected source_sha256 does not match current inputs"
        )
    if (
        embedded["official_result_sha256"]
        != authoritative["official_result_sha256"]
    ):
        raise ValueError(
            "lifecycle expected official_result_sha256 does not match evaluation inputs"
        )


def _validate_age(created_at, *, scheduled_first_pitch, max_age_days, label):
    if scheduled_first_pitch is None:
        if max_age_days is not None:
            raise ValueError("max_age_days requires scheduled_first_pitch")
        return
    pitch = _aware_datetime(scheduled_first_pitch, "scheduled first pitch")
    age = pitch - created_at
    if age <= timedelta(0):
        raise ValueError(f"{label} is future-dated or post-first-pitch")
    if max_age_days is not None:
        _validate_max_age_days(max_age_days)
        if age > timedelta(days=max_age_days):
            raise ValueError(f"{label} is stale")


def _validate_max_age_days(value, *, required=False):
    if value is None and not required:
        return
    if (
        type(value) is not int
        or value < 0
        or value > _MAX_CALIBRATION_AGE_DAYS
    ):
        raise ValueError(
            "max_age_days must be an integer between 0 and 36500"
        )


def _verify_checksum(value: Mapping[str, Any], label: str) -> None:
    claimed = _hash(value.get("sha256"), f"{label} sha256")
    actual = canonical_json_hash(value, omit_sha256=True)
    if claimed != actual:
        raise ValueError(f"{label} checksum mismatch")


def _verify_live_checksum(value: Mapping[str, Any], field: str, label: str) -> None:
    claimed = _hash(value.get(field), f"{label} {field}")
    payload = dict(value)
    payload.pop(field, None)
    encoded = canonical_json_bytes(payload) + b"\n"
    actual = "sha256:" + hashlib.sha256(encoded).hexdigest()
    if claimed != actual:
        raise ValueError(f"{label} checksum mismatch")


def _live_value_hash(value: Any) -> str:
    encoded = canonical_json_bytes(value) + b"\n"
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _snapshot(value: Mapping[str, Any] | bytes, label: str) -> dict[str, Any]:
    if type(value) is bytes:
        try:
            decoded = json.loads(
                value,
                object_pairs_hook=_strict_object,
                parse_constant=_reject_constant,
            )
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
            raise ValueError(f"{label} is invalid JSON") from error
        return dict(_mapping(decoded, label))
    return dict(_mapping(_json_value(value, label), label))


def _strict_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _reject_constant(value):
    raise ValueError(f"non-finite JSON number: {value}")


def _json_value(value: Any, label: str) -> Any:
    if isinstance(value, Mapping):
        result = {}
        try:
            items = list(value.items())
        except Exception as error:
            raise ValueError(f"{label} cannot be materialized") from error
        for key, item in items:
            if type(key) is not str:
                raise ValueError(f"{label} keys must be strings")
            if key in result:
                raise ValueError(f"{label} contains duplicate keys")
            result[key] = _json_value(item, f"{label}.{key}")
        return result
    if isinstance(value, (list, tuple)):
        return [_json_value(item, label) for item in value]
    if type(value) is float and not math.isfinite(value):
        raise ValueError(f"{label} must be finite")
    if value is None or type(value) in {str, int, float, bool}:
        return value
    raise ValueError(f"{label} contains unsupported {type(value).__name__}")


def _mapping(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{label} must be an object")
    try:
        return dict(value)
    except Exception as error:
        raise ValueError(f"{label} cannot be materialized") from error


def _closed(value: Mapping[str, Any], expected: frozenset[str], label: str) -> None:
    actual = set(value)
    if actual != expected:
        unknown = sorted(actual - expected)
        missing = sorted(expected - actual)
        detail = []
        if unknown:
            detail.append("unknown=" + ",".join(unknown))
        if missing:
            detail.append("missing=" + ",".join(missing))
        raise ValueError(f"{label} fields are invalid ({'; '.join(detail)})")


def _text(value: Any, label: str) -> str:
    if type(value) is not str or not value or value.strip() != value:
        raise ValueError(f"{label} must be canonical non-empty text")
    return value


def _hash(value: Any, label: str) -> str:
    if type(value) is not str or _SHA256.fullmatch(value) is None:
        raise ValueError(f"{label} must be a canonical sha256")
    return value


def _optional_hash(value: Any, label: str) -> str | None:
    return None if value is None else _hash(value, label)


def _hash_list(value: Any, label: str) -> list[str]:
    if (
        type(value) is not list
        or not value
        or value != sorted(set(value))
    ):
        raise ValueError(f"{label} must be a sorted nonempty unique list")
    return [_hash(item, label) for item in value]


def _hash_list_allow_empty(value: Any, label: str) -> list[str]:
    if type(value) is not list or value != sorted(set(value)):
        raise ValueError(f"{label} must be a sorted unique list")
    return [_hash(item, label) for item in value]


def _commit_hash(value: Any, label: str) -> str:
    if type(value) is not str or _COMMIT.fullmatch(value) is None:
        raise ValueError(f"{label} must be a full Git commit")
    return value


def _number(value: Any, label: str) -> float:
    if type(value) not in {int, float}:
        raise ValueError(f"{label} must be numeric")
    try:
        result = float(value)
    except (OverflowError, ValueError) as error:
        raise ValueError(f"{label} is outside its numeric domain") from error
    if not math.isfinite(result):
        raise ValueError(f"{label} must be finite")
    return result


def _probability(value: Any, label: str) -> float:
    result = _number(value, label)
    if not 0.0 <= result <= 1.0:
        raise ValueError(f"{label} must be between zero and one")
    return result


def _count(value: Any, label: str) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"{label} must be a nonnegative integer")
    return value


def _optional_count(value: Any, label: str) -> int | None:
    return None if value is None else _count(value, label)


def _handoff_datetime(value: Any, label: str) -> datetime:
    result = _aware_datetime(value, label)
    if result.utcoffset() != timedelta(hours=9):
        raise ValueError(f"{label} must use KST")
    return result


def _optional_handoff_datetime(value: Any, label: str) -> datetime | None:
    return None if value is None else _handoff_datetime(value, label)


def _iso_date(value: Any, label: str) -> str:
    if type(value) is not str:
        raise ValueError(f"{label} must be an ISO date")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as error:
        raise ValueError(f"{label} must be an ISO date") from error
    if parsed.isoformat() != value:
        raise ValueError(f"{label} must be an ISO date")
    return value


def _aware_datetime(value: Any, label: str) -> datetime:
    if isinstance(value, datetime):
        result = value
    elif type(value) is str:
        try:
            result = datetime.fromisoformat(value)
        except ValueError as error:
            raise ValueError(f"{label} must be an ISO datetime") from error
    else:
        raise ValueError(f"{label} must be an ISO datetime")
    if result.tzinfo is None or result.utcoffset() is None:
        raise ValueError(f"{label} must be timezone-aware")
    return result


__all__ = [
    "ACCEPTANCE_SCHEMA",
    "APPROVAL_SCHEMA",
    "COMPONENTS",
    "EVALUATOR_SCHEMA",
    "LIFECYCLE_STATES",
    "canonical_json_bytes",
    "canonical_json_hash",
    "build_paired_cohort",
    "chronological_blocks",
    "compile_repeated_error_replay",
    "compact_lifecycle",
    "lifecycle_allows_first_five_shadow",
    "normalize_live_game_artifact",
    "normalize_live_slate_artifact",
    "paired_bootstrap_interval",
    "load_repeated_error_replay_root",
    "replay_variant_components",
    "resolve_calibration_lifecycle",
    "validate_acceptance_manifest",
    "validate_approval_manifest",
    "validate_lifecycle_proof",
]
