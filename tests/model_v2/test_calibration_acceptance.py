from copy import deepcopy
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
import ctypes
from datetime import datetime, timedelta, timezone
import errno
import hashlib
import importlib
import json
import math
import shutil
import sys
from pathlib import Path
import tempfile
import unittest
from threading import Barrier
from unittest.mock import patch


KST = timezone(timedelta(hours=9))
SHA_A = "sha256:" + "a" * 64
SHA_B = "sha256:" + "b" * 64
SHA_C = "sha256:" + "c" * 64
SHA_D = "sha256:" + "d" * 64
SHA_E = "sha256:" + "e" * 64
SHA_F = "sha256:" + "f" * 64
COMMIT_A = "1" * 40
COMMIT_B = "2" * 40


def _module(test_case):
    try:
        return importlib.import_module(
            "analysis_tools.model_v2.calibration_acceptance"
        )
    except ModuleNotFoundError:
        test_case.fail("calibration_acceptance module is not implemented")


def _seal(value):
    payload = deepcopy(value)
    payload.pop("sha256", None)
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    value["sha256"] = "sha256:" + hashlib.sha256(encoded).hexdigest()
    return value


def _live_hash(value):
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8") + b"\n"
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _handoff_candidate(player_id):
    return {
        "player_id": player_id,
        "role": "closer",
        "tier": "A",
        "component_quality": 0.90,
        "availability_probability": 0.85,
        "average_entry_inning": 8.0,
        "workload_pitches_previous_3_days": 20,
        "inherited_runner_appearances_previous_30_days": 4,
        "recent_entered_with_runners": 5,
        "recent_inherited_runners_scored": 1,
        "season_inherited_runners": 12,
        "season_inherited_runners_scored": 3,
        "inherited_runner_fields_observed": True,
        "inherited_runner_prior_source": "season_to_date",
        "shrunk_inherited_runner_rate": 0.25,
        "window_as_of": "2026-07-21T18:30:00+09:00",
        "prior_only": False,
    }


def _handoff_evidence(team_id="HOME"):
    return {
        "status": "calibrated",
        "residual_mean_delta_runs": 0.10,
        "residual_sigma_delta": 0.05,
        "residual_upper_tail_probability": 0.10,
        "residual_cluster_increment_runs": 0.20,
        "confidence": 0.80,
        "evidence": {
            "completed_innings": 4,
            "projected_handoff_inning": 5,
            "expected_outs_remaining": 1.5,
            "tier_mixture_inning": 5,
            "early_entry": False,
            "team_id": team_id,
            "window_as_of": "2026-07-21T18:30:00+09:00",
            "source_as_of": "2026-07-21T17:00:00+09:00",
            "season_role_quality_as_of": "2026-07-21T17:00:00+09:00",
            "workload_window": {
                "start": "2026-07-18",
                "end": "2026-07-20",
                "as_of": "2026-07-21T18:30:00+09:00",
            },
            "inherited_runner_window": {
                "start": "2026-06-21",
                "end": "2026-07-20",
                "as_of": "2026-07-21T18:30:00+09:00",
            },
            "eligible_bridge_relief_count": 2,
            "eligible_player_ids": ["rp-a", "rp-b"],
            "candidate_pair": [
                _handoff_candidate("rp-a"),
                _handoff_candidate("rp-b"),
            ],
            "replacement_quality_drop": 0.0,
            "inherited_runner_sample": 10,
            "inherited_runner_fields_observed": True,
            "inherited_runner_rate": 0.25,
            "inherited_runner_prior_source": "candidate_pair_shrunk",
            "base_bridge_mean_runs": 0.40,
            "base_bridge_uncertainty": 0.20,
        },
        "artifact_sha256": SHA_B,
    }


def _decision(status, artifact_sha256, metrics_sha256):
    return {
        "status": status,
        "artifact_sha256": artifact_sha256,
        "metrics_sha256": metrics_sha256,
    }


def _canonical_hash(value):
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _interval(delta=-0.1, *, row_count=100, game_count=None, selective=False):
    value = {
        "point_estimate": delta,
        "lower": delta - 0.01,
        "upper": delta + 0.01,
        "confidence_level": 0.95,
        "interval": "two_sided_percentile",
        "resamples": 2000,
        "seed": 20260714,
        "resampling_unit": "game",
        "game_count": row_count if game_count is None else game_count,
        "row_count": row_count,
    }
    if selective:
        value.pop("row_count")
        value.update({
            "effective_resamples": 2000,
            "attempted_resamples": 2000,
            "discarded_empty_retained": 0,
            "maximum_attempts": 40000,
            "sampling_design": "paired_game_cluster_discard_empty_retained",
            "retained_game_count": 36,
            "complete_row_count": row_count,
            "retained_row_count": 36,
        })
    return value


def _loss(delta=-0.1, *, row_count=100, game_count=None):
    return {
        "baseline": 1.0,
        "candidate": 1.0 + delta,
        "delta": delta,
        "interval": _interval(
            delta, row_count=row_count, game_count=game_count
        ),
    }


def _first_five_metric_bundle(*, passed, score_rows, market_rows):
    return {
        "signed_bias": {
            "candidate": 0.0 if passed else None,
            "baseline": 0.1 if passed else None,
        },
        "scoring_share_error": 0.0 if passed else None,
        "first_five_mae_delta": (
            _loss(row_count=score_rows) if passed else None
        ),
        "first_five_brier_delta": (
            _loss(-0.01, row_count=market_rows) if passed else None
        ),
        "full_game_total_mae_delta": (
            _loss(-0.01, row_count=score_rows) if passed else None
        ),
        "five_bin_ece": {
            "candidate": 0.01 if passed else None,
            "baseline": 0.02 if passed else None,
            "bins": [[0.0, 0.2], [0.2, 0.4], [0.4, 0.6], [0.6, 0.8], [0.8, 1.0]],
        },
        "selection_share": {
            "over": 0.5 if passed else None,
            "under": 0.5 if passed else None,
            "acceptance_gate": False,
        },
    }


def _cohort(phase, count):
    prefix = "initial" if phase == "initial_validation" else "replay"
    game_ids = [f"{prefix}-{index:03d}" for index in range(count)]
    material = {
        "phase": phase,
        "available_game_ids": game_ids,
        "included_game_ids": game_ids,
        "exclusions": [],
    }
    return {
        **material,
        "denominators": {
            "available_games": count,
            "baseline_eligible_games": count,
            "paired_games": count,
            "candidate_specific_exclusions": 0,
            "candidate_specific_exclusion_rate": 0.0,
        },
        "candidate_exclusion_gate": {
            "passed": True,
            "maximum": 0.10,
            "actual": 0.0,
        },
        "diagnostic_slices": {
            "repeated_error": {
                "available_game_ids": [],
                "available_row_count": 0,
                "game_ids": [],
                "row_count": 0,
                "acceptance_gate": False,
            }
        },
        "cohort_sha256": _canonical_hash(material),
    }


def _replay_row_hash(variant, game_id):
    return _canonical_hash({"variant": variant, "game_id": game_id})


def _first_five_phase(phase, *, passed, candidate_variant="first-five"):
    count = 100 if phase == "initial_validation" else 50
    market = 60 if phase == "initial_validation" else 30
    gate_value = True if passed else None
    metric_bundle = _first_five_metric_bundle(
        passed=passed, score_rows=count if passed else 0,
        market_rows=market if passed else 0,
    )
    prefix = "initial" if phase == "initial_validation" else "replay"
    game_ids = [f"{prefix}-{index:03d}" for index in range(count)]
    score_identities = [
        {
            "game_id": game_id,
            "game_date": (
                "2026-03-01" if phase == "initial_validation" else "2026-07-01"
            ),
            "baseline_row_sha256": _replay_row_hash("baseline", game_id),
            "candidate_row_sha256": _replay_row_hash(candidate_variant, game_id),
        }
        for game_id in game_ids[:count if passed else 0]
    ]
    sizes = [
        count // 3 + (1 if index < count % 3 else 0)
        for index in range(3)
    ]
    market_sizes = [
        market // 3 + (1 if index < market % 3 else 0)
        for index in range(3)
    ]
    market_score_identities = []
    offset = 0
    for size, market_size in zip(sizes, market_sizes):
        market_score_identities.extend(
            score_identities[offset:offset + market_size]
        )
        offset += size
    market_identities = [
        {**identity, "product_id": "first_five_total"}
        for identity in market_score_identities
    ]
    blocks = []
    if passed:
        block_date = "2026-03-01" if phase == "initial_validation" else "2026-07-01"
        for index, (size, market_size) in enumerate(zip(sizes, market_sizes), 1):
            start = sum(sizes[:index - 1])
            block_identities = score_identities[start:start + size]
            block_game_ids = [item["game_id"] for item in block_identities]
            block_game_set = frozenset(block_game_ids)
            block_market_identities = [
                item for item in market_identities
                if item["game_id"] in block_game_set
            ]
            blocks.append({
                "index": index,
                "row_count": size,
                "start": {"game_date": block_date, "game_id": block_game_ids[0]},
                "end": {"game_date": block_date, "game_id": block_game_ids[-1]},
                "game_ids": block_game_ids,
                "score_row_identities": block_identities,
                "market_row_identities": block_market_identities,
                "denominators": {
                    "score_rows": size,
                    "market_rows": len(block_market_identities),
                },
                "metrics": _first_five_metric_bundle(
                    passed=True,
                    score_rows=size,
                    market_rows=len(block_market_identities),
                ),
            })
    return {
        "phase": phase,
        "denominators": {
            "candidate_rows": count,
            "score_rows": count if passed else 0,
            "market_rows": market if passed else 0,
            "excluded_score_rows": 0 if passed else count,
            "excluded_market_rows": (count - market) if passed else 0,
        },
        "exclusion_reasons": {
            "score": {} if passed else {"score_fields_missing": count},
            "market": (
                {"market_or_non_push_missing": count - market} if passed else {}
            ),
        },
        "blocks": blocks,
        "score_row_identities": score_identities,
        "market_row_identities": market_identities,
        "floor_gate": {
            "passed": passed,
            "required_score_rows": count,
            "required_market_rows": market,
            "actual_score_rows": count if passed else 0,
            "actual_market_rows": market if passed else 0,
        },
        "metrics": {
            **metric_bundle,
            "block_signed_bias": [
                {"index": index, "candidate": 0.0}
                for index in range(1, 4)
            ] if passed else [],
        },
        "gates": {
            "absolute_signed_bias": {"passed": gate_value, "minimum": None, "maximum": 0.35, **({"actual": 0.0} if passed else {})},
            "block_absolute_signed_bias": {"passed": gate_value, "maximum": 0.5},
            "scoring_share_error": {"passed": gate_value, "minimum": None, "maximum": 0.05, **({"actual": 0.0} if passed else {})},
            "first_five_mae_point_improvement": {"passed": gate_value, **({"actual": -0.1} if passed else {})},
            "first_five_mae_upper_delta": {"passed": gate_value, "maximum": 0.05, **({"actual": -0.1 + 0.01} if passed else {})},
            "first_five_brier_upper_delta": {"passed": gate_value, "maximum": 0.01, **({"actual": 0.0} if passed else {})},
            "full_game_total_mae_upper_delta": {"passed": gate_value, "maximum": 0.10, **({"actual": 0.0} if passed else {})},
            "five_bin_ece": {"passed": gate_value, "minimum": None, "maximum": 0.08, **({"actual": 0.01} if passed else {})},
        },
    }


def _component_report(name, status):
    if name == "first_five":
        passed = status == "passed"
        return {
            "component": name,
            "status": status,
            "phases": {
                phase: _first_five_phase(phase, passed=passed)
                for phase in ("initial_validation", "frozen_replay")
            },
            "gates": {
                "pregame_feature_lineage": {"passed": True, "hindsight_fields": []},
                "candidate_specific_exclusion": {
                    phase: {"passed": True, "maximum": 0.10, "actual": 0.0}
                    for phase in ("initial_validation", "frozen_replay")
                },
            },
            "diagnostic_slices": {
                "repeated_error": {
                    phase: {"row_count": 0, "acceptance_gate": False}
                    for phase in ("initial_validation", "frozen_replay")
                }
            },
        }
    passed = status == "passed"
    phase_metrics = (
        {
            "bridge_mae_delta": None,
            "q90_coverage": 0.9 if passed else None,
            "q90_pinball": {
                "baseline": 0.2 if passed else None,
                "candidate": 0.1 if passed else None,
            },
        }
        if name == "handoff"
        else {
            "retention": 0.6 if passed else None,
            "complete_baseline_brier": 0.2 if passed else None,
            "retained_brier": 0.1 if passed else None,
            "rejected_brier": 0.3 if passed else None,
            "selective_brier_delta": None,
            "overlap_games": 36 if passed else 0,
        }
    )
    phase_gates = (
        {
            "bridge_mae_nonregression": {"passed": True if passed else None, **({"actual": -0.1} if passed else {})},
            "bridge_mae_upper_delta": {"passed": True if passed else None, "maximum": 0.1, **({"actual": -0.1 + 0.01} if passed else {})},
            "q90_coverage": {"passed": True if passed else None, "minimum": 0.85, "maximum": 0.95},
            "q90_pinball_improvement": {"passed": True if passed else None},
        }
        if name == "handoff"
        else {
            "retention_partition": {"passed": True if passed else None, "invalid_boolean_rows": 0},
            "retention": {"passed": True if passed else None, "minimum": 0.6, "maximum": None, **({"actual": 0.6} if passed else {})},
            "retained_brier_improvement": {"passed": True if passed else None},
            "selective_brier_upper_delta": {"passed": True if passed else None, "maximum": 0.01, **({"actual": -0.1 + 0.01} if passed else {})},
            "rejected_brier_worse": {"passed": True if passed else None},
        }
    )
    phases = {}
    for phase in ("initial_validation", "frozen_replay"):
        game_ids = _phase_game_ids(phase)
        if name == "handoff":
            candidate_population = sorted(
                [
                    _handoff_population_identity("handoff", game_id, team_id)
                    for game_id in game_ids
                    for team_id in _replay_team_ids(game_id)
                ],
                key=lambda row: (row["game_date"], row["game_id"], row["team_id"]),
            )
            early_population = candidate_population if passed else []
            excluded_population = [] if passed else candidate_population
            handoff_rows = len(early_population)
        else:
            candidate_population = [
                _conversion_population_identity("run-conversion", game_id)
                for game_id in game_ids
            ]
            active_population = candidate_population if passed else []
            inactive_population = [] if passed else candidate_population
            complete_population = active_population
            retained_n = int(len(complete_population) * 0.6)
            retained_population = complete_population[:retained_n]
            rejected_population = complete_population[retained_n:]
            conversion_rows = len(active_population)
        phases[phase] = {
            "population_identities": (
                {
                    "candidate_rows": candidate_population,
                    "early_exit_rows": early_population,
                    "excluded_rows": excluded_population,
                }
                if name == "handoff"
                else {
                    "candidate_products": candidate_population,
                    "active_non_push": active_population,
                    "inactive_push_or_missing": inactive_population,
                    "complete_active_baseline": complete_population,
                    "baseline_priority_ineligible": [],
                    "retained": retained_population,
                    "rejected": rejected_population,
                }
            ),
            "denominators": (
                {
                    "candidate_rows": len(candidate_population),
                    "early_exit_games": len(game_ids) if passed else 0,
                    "early_exit_rows": handoff_rows,
                    "represented_teams": 6 if passed else 0,
                }
                if name == "handoff"
                else {
                    "candidate_products": len(candidate_population),
                    "active_non_push": conversion_rows,
                    "complete_active_baseline": conversion_rows,
                    "complete_active_games": conversion_rows,
                    "retained": len(retained_population),
                    "retained_games": len(retained_population),
                    "rejected": len(rejected_population),
                }
            ),
            "exclusion_reasons": (
                {
                    "not_early_exit_or_missing_bridge_label": len(
                        excluded_population
                    )
                }
                if name == "handoff"
                else {
                    "inactive_push_or_missing": len(inactive_population),
                    "baseline_priority_ineligible": 0,
                }
            ),
            "floor_gate": (
                {
                    "passed": passed,
                    "minimum_games": 40 if phase == "initial_validation" else None,
                    "minimum_rows": None if phase == "initial_validation" else 20,
                    "minimum_teams": 5 if phase == "initial_validation" else 1,
                }
                if name == "handoff"
                else {
                    "passed": passed,
                    "minimum_products": 60 if phase == "initial_validation" else 30,
                }
            ),
            "metrics": deepcopy(phase_metrics),
            "gates": deepcopy(phase_gates),
        }
        if passed and name == "handoff":
            phases[phase]["metrics"]["bridge_mae_delta"] = _loss(
                row_count=handoff_rows, game_count=len(game_ids)
            )
        if passed and name == "run_conversion":
            phases[phase]["metrics"].update({
                "retention": 0.6,
                "overlap_games": len(retained_population),
            })
            phases[phase]["metrics"]["selective_brier_delta"] = {
                "delta": -0.1,
                "interval": _interval(
                    -0.1,
                    row_count=conversion_rows,
                    game_count=conversion_rows,
                    selective=True,
                ),
            }
            interval = phases[phase]["metrics"]["selective_brier_delta"][
                "interval"
            ]
            interval["retained_game_count"] = len(retained_population)
            interval["retained_row_count"] = len(retained_population)
    invariant_names = (
        ["late_draw_byte_identity"]
        if name == "handoff"
        else ["raw_probability_byte_identity", "per_product_brier_byte_identity", "score_array_byte_identity"]
    )
    invariant_gates = {
        key: {"passed": True, "compared_rows": 0, "mismatch_rows": 0}
        for key in invariant_names
    }
    if name == "handoff":
        invariant_gates["late_draw_byte_identity"]["compared_rows"] = (
            sum(
                len(value["population_identities"]["candidate_rows"])
                for value in phases.values()
            )
        )
    elif name == "run_conversion":
        compared = sum(
            len(value["population_identities"]["active_non_push"])
            for value in phases.values()
        )
        invariant_gates["raw_probability_byte_identity"]["compared_rows"] = compared
        invariant_gates["per_product_brier_byte_identity"]["compared_rows"] = compared
        invariant_gates["score_array_byte_identity"]["compared_rows"] = sum(
            len(value["population_identities"]["candidate_products"])
            for value in phases.values()
        )
    return {
        "component": name,
        "status": status,
        "phases": phases,
        "gates": {
            **invariant_gates,
            "candidate_specific_exclusion": {
                phase: {"passed": True, "maximum": 0.10, "actual": 0.0}
                for phase in ("initial_validation", "frozen_replay")
            },
        },
    }


def _replay_root(variant, artifact_hash=None):
    components = {
        "baseline": (),
        "first-five": ("first_five",),
        "handoff": ("handoff",),
        "run-conversion": ("run_conversion",),
        "combined": ("first_five", "handoff", "run_conversion"),
    }[variant]
    artifacts = expected_lineage()["artifact_sha256"]
    lineage = {
        name: (
            {
                "sha256": artifacts[name],
                "implementation_revision": COMMIT_A,
                "source_sha256": [SHA_A],
            }
            if name in components
            else None
        )
        for name in ("first_five", "handoff", "run_conversion")
    }
    row_game_ids = [
        *[f"initial-{index:03d}" for index in range(100)],
        *[f"replay-{index:03d}" for index in range(50)],
    ]
    return {
        "variant": variant,
        "sha256": artifact_hash or SHA_E,
        "rows_file_sha256": SHA_A,
        "snapshot_identity_sha256": SHA_B,
        "config_sha256": SHA_D,
        "fitted_sha256": SHA_C,
        "compiler_commit": COMMIT_A,
        "simulator_commit": COMMIT_B,
        "model_revision": "2.0",
        "seed": 20260714,
        "artifact_lineage": lineage,
        "candidate_n": len(row_game_ids),
        "eligible_n": len(row_game_ids),
        "excluded_n": 0,
        "exclusions": [],
        "rows": [
            {
                "game_id": game_id,
                "game_date": (
                    "2026-03-01"
                    if game_id.startswith("initial")
                    else "2026-07-01"
                ),
                "scheduled_first_pitch": (
                    "2026-03-01T18:30:00+09:00"
                    if game_id.startswith("initial")
                    else "2026-07-01T18:30:00+09:00"
                ),
                "sha256": _replay_row_hash(variant, game_id),
                "home_team": _replay_team_ids(game_id)[0],
                "away_team": _replay_team_ids(game_id)[1],
                "product_ids": ["full_game_total"],
                "late_draws_sha256": SHA_A,
                "score_array_sha256": SHA_B,
            }
            for game_id in row_game_ids
        ],
    }


def _replay_team_ids(game_id):
    index = int(game_id.rsplit("-", 1)[1])
    return f"TEAM-{index % 6}", f"TEAM-{(index + 1) % 6}"


def _phase_game_ids(phase):
    prefix, count = (
        ("initial", 100) if phase == "initial_validation" else ("replay", 50)
    )
    return [f"{prefix}-{index:03d}" for index in range(count)]


def _handoff_population_identity(variant, game_id, team_id):
    return {
        "game_id": game_id,
        "game_date": "2026-03-01" if game_id.startswith("initial") else "2026-07-01",
        "team_id": team_id,
        "baseline_row_sha256": _replay_row_hash("baseline", game_id),
        "candidate_row_sha256": _replay_row_hash(variant, game_id),
        "baseline_late_draws_sha256": SHA_A,
        "candidate_late_draws_sha256": SHA_A,
    }


def _conversion_population_identity(variant, game_id):
    return {
        "game_id": game_id,
        "game_date": "2026-03-01" if game_id.startswith("initial") else "2026-07-01",
        "product_id": "full_game_total",
        "baseline_row_sha256": _replay_row_hash("baseline", game_id),
        "candidate_row_sha256": _replay_row_hash(variant, game_id),
        "baseline_raw_probability_sha256": SHA_C,
        "candidate_raw_probability_sha256": SHA_C,
        "baseline_brier_sha256": SHA_D,
        "candidate_brier_sha256": SHA_D,
        "baseline_score_array_sha256": SHA_B,
        "candidate_score_array_sha256": SHA_B,
    }


def _acceptance_cohorts():
    cohorts = {
        name: {
            phase: _cohort(
                phase, 100 if phase == "initial_validation" else 50
            )
            for phase in ("initial_validation", "frozen_replay")
        }
        for name in ("first_five", "handoff", "run_conversion")
    }
    cohorts["combined"] = {}
    return cohorts


def _feature_lineage(authoritative_references=None):
    families = {}
    specifications = {
        "starter": ({"home": {"starter_id": "H"}, "away": {"starter_id": "A"}}, ("final_snapshot", "baseball_evidence")),
        "offense": ({"home": {"traffic_mean": 1.0}, "away": {"traffic_mean": 1.0}}, ("final_snapshot", "baseball_evidence", "visual_response")),
        "bullpen": ({"home": {"bridge_runs": 1.0}, "away": {"bridge_runs": 1.0}}, ("baseball_evidence",)),
        "handoff": ({"home": {"status": "available"}, "away": {"status": "available"}}, ("baseball_evidence",)),
        "context": ({"uncertainty": 0.1}, ("game_context",)),
        "market": ({"thresholds": {"full_game_total": 8.5}}, ("market_thresholds",)),
    }
    for name, (material, source_kinds) in specifications.items():
        if authoritative_references is None:
            sources = [
                {
                    "source_id": f"opaque-{name}-{source_kind}",
                    "source_kind": source_kind,
                    "source_sha256": SHA_A,
                    "as_of": "2026-07-21T17:00:00+09:00",
                    "evidence_class": "immutable_pregame",
                }
                for source_kind in source_kinds
            ]
        else:
            sources = [
                {
                    **source,
                    "evidence_class": "immutable_pregame",
                }
                for source in authoritative_references
                if source["source_kind"] in source_kinds
            ]
        families[name] = {
            "material": material,
            "input_sha256": _canonical_hash(material),
            "fields": _leaf_paths(material),
            "sources": sources,
        }
    lineage = {
        "schema_version": "calibration-feature-lineage.v1",
        "families": families,
        "sha256": None,
    }
    lineage["sha256"] = _canonical_hash({
        key: value for key, value in lineage.items() if key != "sha256"
    })
    return lineage


def _authoritative_source_references(lineage):
    by_id = {}
    for family in lineage["families"].values():
        for source in family["sources"]:
            by_id[source["source_id"]] = {
                key: source[key]
                for key in ("source_id", "source_kind", "source_sha256", "as_of")
            }
    return [by_id[source_id] for source_id in sorted(by_id)]


def _reseal_feature_lineage(row):
    lineage = row["feature_lineage"]
    for family in lineage["families"].values():
        family["fields"] = _leaf_paths(family["material"])
        family["input_sha256"] = _canonical_hash(family["material"])
    lineage["sha256"] = _canonical_hash({
        key: value for key, value in lineage.items() if key != "sha256"
    })
    row["identity"]["feature_lineage_sha256"] = lineage["sha256"]


def _leaf_paths(value, prefix=""):
    if isinstance(value, dict):
        return [
            path
            for key in sorted(value)
            for path in _leaf_paths(
                value[key], f"{prefix}.{key}" if prefix else key
            )
        ]
    if isinstance(value, list):
        return [
            path
            for index, item in enumerate(value)
            for path in _leaf_paths(item, f"{prefix}[{index}]")
        ]
    return [prefix]


def _write_authoritative_frozen_snapshot(replay_root):
    repository_root = replay_root.parent
    pregame_root = repository_root / "data" / "pregame"
    manifest_root = pregame_root / "2026-07-21" / "final" / "v2-input"
    source_root = repository_root / "frozen-sources"
    manifest_root.mkdir(parents=True)
    source_root.mkdir()
    source_specs = (
        ("opaque-final", "final_snapshot"),
        ("opaque-baseball", "baseball_evidence"),
        ("opaque-visual", "visual_response"),
        ("opaque-context", "game_context"),
        ("opaque-market", "market_thresholds"),
    )
    manifest_sources = []
    authoritative = []
    for source_id, source_kind in source_specs:
        relative = f"frozen-sources/{source_id}.json"
        payload_value = {"source_id": source_id, "source_kind": source_kind}
        if source_kind == "final_snapshot":
            payload_value = {
                "schema_version": "kbo-pregame-snapshot.v1",
                "games": [{
                    "game_id": "20260721-AWAY-HOME-01",
                    "game_date": "2026-07-21",
                    "scheduled_first_pitch": "2026-07-21T18:30:00+09:00",
                    "home_team_id": "HOME",
                    "away_team_id": "AWAY",
                    "referenced_source_ids": [
                        "opaque-baseball",
                        "opaque-visual",
                        "opaque-context",
                        "opaque-market",
                    ],
                }],
            }
        payload = json.dumps(
            payload_value,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        (repository_root / relative).write_bytes(payload)
        source_hash = "sha256:" + hashlib.sha256(payload).hexdigest()
        manifest_sources.append({
            "source_id": source_id,
            "kind": source_kind,
            "path": relative,
            "sha256": source_hash,
            "captured_at": "2026-07-21T17:00:00+09:00",
        })
        authoritative.append({
            "source_id": source_id,
            "source_kind": source_kind,
            "source_sha256": source_hash,
            "as_of": "2026-07-21T17:00:00+09:00",
        })
    manifest = {
        "schema_version": "live-source-manifest.v1",
        "game_date": "2026-07-21",
        "generated_at": "2026-07-21T17:00:00+09:00",
        "phase": "FINAL",
        "final_snapshot_source_id": "opaque-final",
        "fitted_contract": {
            "feature_schema_hash": SHA_A,
            "parameter_hash": SHA_B,
            "fitted_artifact_hash": SHA_C,
        },
        "sources": manifest_sources,
    }
    manifest_bytes = json.dumps(
        manifest, sort_keys=True, separators=(",", ":")
    ).encode()
    (manifest_root / "manifest.json").write_bytes(manifest_bytes)
    return (
        pregame_root,
        "sha256:" + hashlib.sha256(manifest_bytes).hexdigest(),
        sorted(authoritative, key=lambda source: source["source_id"]),
    )


def _write_replay_publication(root, mutate=None, *, raw_row=None):
    frozen_root, snapshot_sha256, authoritative_sources = (
        _write_authoritative_frozen_snapshot(root)
    )
    lineage = _feature_lineage(authoritative_sources)
    source_hashes = sorted({
        source["source_sha256"] for source in authoritative_sources
    })
    identity = {
        "snapshot_sha256": snapshot_sha256,
        "source_sha256": source_hashes,
        "feature_lineage_sha256": lineage["sha256"],
        "source_reference_map_sha256": _canonical_hash({
            "references": authoritative_sources
        }),
        "config_sha256": SHA_D,
        "fitted_sha256": SHA_C,
        "game_id": "20260721-AWAY-HOME-01",
        "game_date": "2026-07-21",
        "scheduled_first_pitch": "2026-07-21T18:30:00+09:00",
        "home_team": "HOME",
        "away_team": "AWAY",
        "model_revision": "2.0",
        "seed": 20260714,
    }
    row = {
        "schema_version": "calibration-replay-row.v1",
        "variant": "baseline",
        "active_components": [],
        "game_id": identity["game_id"],
        "game_date": identity["game_date"],
        "scheduled_first_pitch": identity["scheduled_first_pitch"],
        "identity": identity,
        "artifact_sha256": {
            "first_five": None,
            "handoff": None,
            "run_conversion": None,
        },
        "source_sha256": source_hashes,
        "feature_lineage": lineage,
        "scores": {"first_five_total_mean": 4.0, "full_game_total_mean": 8.0},
        "score_array_sha256": SHA_B,
        "late_draws_sha256": SHA_C,
        "market_products": [{
            "product_id": "full_game_total",
            "selected_event": "over",
            "selected_probability": 0.6,
            "probabilities": {"over": 0.6, "under": 0.4, "push": 0.0},
            "line": 7.5,
            "response_active": True,
            "priority_eligible_without_conversion": True,
            "retained": True,
        }],
        "handoff": [
            {
                "team_id": team,
                "expected_starter_outs": 14.5,
                "bridge_mean": 0.5,
                "bridge_q90": 1.0,
                "bridge_draw_count": 10000,
                "bridge_draws_sha256": SHA_D,
            }
            for team in ("HOME", "AWAY")
        ],
        "provenance": {
            "compiler_commit": COMMIT_A,
            "simulator_commit": COMMIT_B,
            "model_revision": "2.0",
            "fitted_provenance": {
                "feature_schema_hash": SHA_A,
                "fitted_artifact_hash": SHA_C,
                "model_version": "2.0",
                "parameter_hash": SHA_B,
                "pitcher_only_ratio_bounds_sample_size": "0",
                "pitcher_only_ratio_bounds_status": "legacy_neutral",
            },
            "authoritative_source_references": authoritative_sources,
        },
        "paired_baseline_row_sha256": None,
        "sha256": None,
    }
    if mutate is not None:
        mutate(row)
    row["sha256"] = _canonical_hash(
        {key: value for key, value in row.items() if key != "sha256"}
    )
    row_bytes = (
        raw_row(row)
        if raw_row is not None
        else json.dumps(row, allow_nan=False, sort_keys=True, separators=(",", ":")).encode()
    ) + b"\n"
    manifest = {
        "schema_version": "calibration-replay-manifest.v1",
        "variant": "baseline",
        "active_components": [],
        "created_at": "2026-07-21T17:00:00+09:00",
        "config_sha256": SHA_D,
        "fitted_sha256": SHA_C,
        "compiler_commit": COMMIT_A,
        "simulator_commit": COMMIT_B,
        "model_revision": "2.0",
        "seed": 20260714,
        "artifact_lineage": {"first_five": None, "handoff": None, "run_conversion": None},
        "paired_baseline_sha256": None,
        "snapshot_identity_sha256": _canonical_hash({"identities": [identity]}),
        "candidate_n": 1,
        "eligible_n": 1,
        "excluded_n": 0,
        "exclusions": [],
        "rows": [{
            "game_id": row["game_id"],
            "game_date": row["game_date"],
            "scheduled_first_pitch": row["scheduled_first_pitch"],
            "sha256": row["sha256"],
            "home_team": row["identity"]["home_team"],
            "away_team": row["identity"]["away_team"],
            "product_ids": ["full_game_total"],
            "late_draws_sha256": row["late_draws_sha256"],
            "score_array_sha256": row["score_array_sha256"],
        }],
        "rows_file_sha256": "sha256:" + hashlib.sha256(row_bytes).hexdigest(),
        "sha256": None,
    }
    manifest["sha256"] = _canonical_hash(
        {key: value for key, value in manifest.items() if key != "sha256"}
    )
    root.mkdir()
    (root / "rows.jsonl").write_bytes(row_bytes)
    (root / "manifest.json").write_text(
        json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n"
    )
    return row, manifest, frozen_root


def expected_lineage():
    return {
        "artifact_sha256": {
            "first_five": SHA_A,
            "handoff": SHA_B,
            "run_conversion": SHA_C,
        },
        "source_sha256": [SHA_A, SHA_B],
        "official_result_sha256": [SHA_E, SHA_F],
        "config_sha256": SHA_D,
        "baseline_sha256": SHA_E,
        "cohort_sha256": _canonical_hash(_acceptance_cohorts()),
        "compiler_commit": COMMIT_A,
        "simulator_commit": COMMIT_B,
        "model_revision": "2.0",
        "evaluator_schema_version": "repeated-error-calibration-evaluator.v1",
        "implementation_revision": COMMIT_A,
    }


def acceptance_manifest(
    *, first_five="passed", handoff="deferred", run_conversion="deferred"
):
    artifacts = expected_lineage()["artifact_sha256"]
    statuses = {
        "first_five": first_five,
        "handoff": handoff,
        "run_conversion": run_conversion,
    }
    metrics = {
        name: _component_report(name, status)
        for name, status in statuses.items()
    }
    metrics["combined"] = {
        "component": "combined",
        "status": "deferred",
        "reason": "candidate_root_not_supplied",
    }
    roots = {
        "baseline": _replay_root("baseline"),
        "first_five": _replay_root("first-five") if artifacts["first_five"] else None,
        "handoff": _replay_root("handoff") if artifacts["handoff"] else None,
        "run_conversion": _replay_root("run-conversion") if artifacts["run_conversion"] else None,
        "combined": None,
    }
    cohorts = _acceptance_cohorts()
    value = {
        "schema_version": "repeated-error-calibration-acceptance.v1",
        "created_at": "2026-07-21T17:00:00+09:00",
        "official_result_sha256": [SHA_E, SHA_F],
        "config_sha256": SHA_D,
        "baseline_sha256": SHA_E,
        "cohort_sha256": _canonical_hash(cohorts),
        "compiler_commit": COMMIT_A,
        "simulator_commit": COMMIT_B,
        "model_revision": "2.0",
        "evaluator_schema_version": (
            "repeated-error-calibration-evaluator.v1"
        ),
        "implementation_revision": COMMIT_A,
        "decisions": {
            "first_five": _decision(
                first_five,
                artifacts["first_five"],
                _canonical_hash(metrics["first_five"]),
            ),
            "handoff": _decision(
                handoff,
                artifacts["handoff"],
                _canonical_hash(metrics["handoff"]),
            ),
            "run_conversion": _decision(
                run_conversion,
                artifacts["run_conversion"],
                _canonical_hash(metrics["run_conversion"]),
            ),
            "combined": _decision(
                "deferred", None, _canonical_hash(metrics["combined"])
            ),
        },
        "evaluation": {
            "implementation_revision": COMMIT_A,
            "bootstrap": {
                "seed": 20260714,
                "resamples": 2000,
                "confidence_level": 0.95,
                "interval": "two_sided_percentile",
                "resampling_unit": "game",
            },
            "date_windows": {
                "initial_validation": {"start": "2026-03-01", "end": "2026-06-18"},
                "frozen_replay": {"start": "2026-06-19", "end": "2026-09-08"},
            },
            "official_result_lineage": {
                "publications": [
                    {
                        "game_date": "2026-03-01",
                        "publication_sha256": SHA_E,
                        "checksum_manifest_sha256": SHA_A,
                        "game_ids": [
                            f"initial-{index:03d}" for index in range(100)
                        ],
                        "excluded_game_ids": [],
                    },
                    {
                        "game_date": "2026-07-01",
                        "publication_sha256": SHA_F,
                        "checksum_manifest_sha256": SHA_B,
                        "game_ids": [
                            f"replay-{index:03d}" for index in range(50)
                        ],
                        "excluded_game_ids": [],
                    },
                ],
                "publication_sha256": [SHA_E, SHA_F],
                "publication_count": 2,
                "game_count": 150,
                "excluded_publications": [],
                "excluded_games": [],
                "excluded_publication_count": 0,
                "excluded_game_count": 0,
            },
            "replay_roots": roots,
            "cohorts": cohorts,
            "metrics": metrics,
            "lifecycle": {
                name: (
                    "replay_accepted" if status == "passed" else "legacy_uncalibrated"
                )
                for name, status in statuses.items()
            },
            "combined_replay_decision": "deferred",
        },
    }
    return _seal(value)


def combined_acceptance_manifest():
    value = acceptance_manifest(
        first_five="passed", handoff="passed", run_conversion="passed"
    )
    evaluation = value["evaluation"]
    evaluation["replay_roots"]["combined"] = _replay_root(
        "combined", artifact_hash=SHA_F
    )
    evaluation["cohorts"]["combined"] = {
        name: deepcopy(evaluation["cohorts"][name]) for name in (
            "first_five", "handoff", "run_conversion"
        )
    }
    evaluation["metrics"]["combined"] = {
        "component": "combined",
        "status": "passed",
        "independent_component_statuses": {
            name: "passed" for name in ("first_five", "handoff", "run_conversion")
        },
        "component_metrics": {
            name: deepcopy(evaluation["metrics"][name]) for name in (
                "first_five", "handoff", "run_conversion"
            )
        },
    }
    first_five = evaluation["metrics"]["combined"]["component_metrics"][
        "first_five"
    ]
    for phase in first_five["phases"].values():
        for identity in phase["score_row_identities"]:
            identity["candidate_row_sha256"] = _replay_row_hash(
                "combined", identity["game_id"]
            )
        for identity in phase["market_row_identities"]:
            identity["candidate_row_sha256"] = _replay_row_hash(
                "combined", identity["game_id"]
            )
        for block in phase["blocks"]:
            for identity in (
                *block["score_row_identities"],
                *block["market_row_identities"],
            ):
                identity["candidate_row_sha256"] = _replay_row_hash(
                    "combined", identity["game_id"]
                )
    for component in ("handoff", "run_conversion"):
        report = evaluation["metrics"]["combined"]["component_metrics"][
            component
        ]
        for phase in report["phases"].values():
            for population in phase["population_identities"].values():
                for identity in population:
                    identity["candidate_row_sha256"] = _replay_row_hash(
                        "combined", identity["game_id"]
                    )
    evaluation["combined_replay_decision"] = "passed"
    value["decisions"]["combined"] = _decision(
        "passed",
        SHA_F,
        _canonical_hash(evaluation["metrics"]["combined"]),
    )
    value["cohort_sha256"] = _canonical_hash(evaluation["cohorts"])
    return _seal(value)


def _resign_component_metrics(manifest, component):
    report = manifest["evaluation"]["metrics"][component]
    manifest["decisions"][component]["metrics_sha256"] = _canonical_hash(report)
    _seal(manifest)


def approval_manifest(acceptance_sha256):
    return _seal(
        {
            "schema_version": "repeated-error-calibration-approval.v1",
            "created_at": "2026-07-21T17:10:00+09:00",
            "acceptance_sha256": acceptance_sha256,
            "approved_components": ["first_five"],
            "approved_by": "explicit-user-approval",
        }
    )


def _normalize_v2(module, artifact):
    return module.normalize_live_game_artifact(
        artifact,
        expected_lineage=expected_lineage(),
        max_age_days=30,
    )


def v2_game_artifact():
    acceptance = acceptance_manifest(
        first_five="deferred",
        handoff="passed",
        run_conversion="deferred",
    )
    proof = {
        "schema_version": "v2-calibration-lifecycle-proof.v1",
        "states": {
            "first_five": "legacy_uncalibrated",
            "handoff": "replay_accepted",
            "run_conversion": "legacy_uncalibrated",
        },
        "combined_replay_decision": "deferred",
        "acceptance_sha256": acceptance["sha256"],
        "approval_sha256": None,
        "acceptance_manifest": acceptance,
        "approval_manifest": None,
        "expected_lineage": expected_lineage(),
        "promotion_eligible": {
            "first_five": False,
            "handoff": False,
            "run_conversion": False,
        },
    }
    lineage = {
        "schema_version": "v2-calibration-lineage.v1",
        "config_sha256": SHA_D,
        "source_sha256": [SHA_A, SHA_B],
        "artifact_sha256": {
            "first_five": None,
            "handoff": SHA_B,
            "run_conversion": None,
        },
        "acceptance_sha256": acceptance["sha256"],
        "approval_sha256": None,
    }
    lifecycle = {
        "schema_version": "v2-calibration-lifecycle.v1",
        "states": {
            "first_five": "legacy_uncalibrated",
            "handoff": "replay_accepted",
            "run_conversion": "legacy_uncalibrated",
        },
        "combined_replay_decision": "deferred",
    }
    def component(value=None):
        return {
            "value": value,
            "opportunities": 0,
            "prior": 0.0,
            "observed": False,
            "eligible": False,
        }

    def unavailable_side():
        return {
            "response_active": False,
            "supported": False,
            "conversion_support_score": None,
            "confidence": 0.0,
            "activation_threshold": None,
            "support_threshold": None,
            "minimum_confidence": None,
            "components": {
                "traffic_lift": component(),
                "damage_lift": component(),
                "conversion_lift": component(),
                "top_six_extra_base_hit_density": component(),
                "top_six_adjacency": {
                    "connected_pairs": 0,
                    "lineup_break_count": 0,
                    "opportunities": 0,
                    "prior": 0.0,
                    "observed": False,
                    "eligible": False,
                },
                "ground_ball_double_play_exposure": component(),
                "runner_advancement": component(),
            },
            "coverage": {
                "visual_players": 0,
                "lineup_size": 9,
                "effective_plate_appearances": 0,
            },
        }

    return {
        "schema_version": "v2-live-game.v2",
        "game_id": "20260721-AWAY-HOME-01",
        "game_date": "2026-07-21",
        "scheduled_first_pitch": "2026-07-21T18:30:00+09:00",
        "mode": "replay",
        "status": "projected",
        "market_status": "partial",
        "provenance": {
            "manifest_hash": SHA_A,
            "config_hash": SHA_D,
            "feature_schema_hash": SHA_B,
            "parameter_hash": SHA_C,
            "fitted_artifact_hash": SHA_E,
            "fitted_artifact_revision": SHA_F,
            "source_hashes": [SHA_A, SHA_B],
            "source_timestamps": {
                "manifest": {"generated_at": "2026-07-21T17:30:00+09:00"},
                "sources": {
                    SHA_A: {"captured_at": "2026-07-21T17:20:00+09:00"},
                    SHA_B: {"captured_at": "2026-07-21T17:25:00+09:00"},
                },
                "snapshot": {},
                "components": {},
            },
            "fitted": {},
        },
        "calibration_lineage": lineage,
        "calibration_lifecycle": lifecycle,
        "calibration_evidence": {
            "first_five": {
                "schema_version": "first-five-calibration-runtime.v1",
                "status": "legacy_uncalibrated",
                "artifact_sha256": None,
                "effective_share": 5.0 / 9.0,
                "source_quality_reason": (
                    "first_five_calibration_artifact_unavailable"
                ),
            },
            "handoff": {
                "home": _handoff_evidence("HOME"),
                "away": _handoff_evidence("AWAY"),
            },
            "run_conversion": {
                "schema_version": "run-conversion-gate.v2",
                "status": "artifact_unavailable",
                "reason": "run_conversion_support_artifact_unavailable",
                "home": unavailable_side(),
                "away": unavailable_side(),
                "aggregation_policy": {
                    "full_game_side": "selected_team",
                    "full_game_handicap": "displayed_selected_team",
                    "first_five_handicap": "displayed_selected_team",
                    "full_game_total_over": "any_active_team_supported",
                    "first_five_total_over": "any_active_team_supported",
                    "total_under": "not_applicable",
                },
            },
        },
        "diagnostics": {},
        "baseball_hash": _live_hash({}),
        "baseball_input_hash": SHA_B,
        "draw_hash": SHA_C,
        "simulation_hash": _live_hash({}),
        "baseball_projection": {},
        "market_evaluation": {},
        "comparison": {},
        "priority_context": {"calibration_lifecycle": proof},
        "quality": {},
        "data_quality": {},
        "response_detail": {},
    }


class CalibrationAcceptanceTest(unittest.TestCase):
    def test_paired_cohort_caps_candidate_exclusions_and_keeps_tags_diagnostic(self):
        module = _module(self)
        baseline = [
            {
                "game_id": f"game-{index:02d}",
                "game_date": f"2026-03-{index + 1:02d}",
                "identity": {"snapshot_sha256": SHA_A, "seed": 20260714},
            }
            for index in range(10)
        ]
        candidate = deepcopy(baseline[:9])
        official = [
            {
                "game_id": row["game_id"],
                "game_date": row["game_date"],
                "repeated_error_tags": (
                    ["first_five_total_direction_instability"]
                    if index in {0, 9}
                    else []
                ),
            }
            for index, row in enumerate(baseline)
        ]

        cohort = module.build_paired_cohort(
            baseline, candidate, official, phase="initial_validation"
        )

        self.assertTrue(cohort["candidate_exclusion_gate"]["passed"])
        self.assertEqual(cohort["denominators"]["baseline_eligible_games"], 10)
        self.assertEqual(cohort["denominators"]["paired_games"], 9)
        self.assertEqual(
            cohort["denominators"]["candidate_specific_exclusion_rate"], 0.1
        )
        self.assertIn("game-00", cohort["included_game_ids"])
        self.assertEqual(
            cohort["diagnostic_slices"]["repeated_error"]["game_ids"],
            ["game-00"],
        )
        self.assertEqual(
            cohort["diagnostic_slices"]["repeated_error"]["available_game_ids"],
            ["game-00", "game-09"],
        )
        self.assertEqual(
            cohort["diagnostic_slices"]["repeated_error"]["available_row_count"],
            2,
        )

        over_limit = module.build_paired_cohort(
            baseline, candidate[:8], official, phase="initial_validation"
        )
        self.assertFalse(over_limit["candidate_exclusion_gate"]["passed"])

    def test_paired_cohort_rejects_mismatched_baseline_candidate_identity(self):
        module = _module(self)
        baseline = [{
            "game_id": "game-01",
            "game_date": "2026-03-01",
            "identity": {"snapshot_sha256": SHA_A, "seed": 20260714},
        }]
        candidate = deepcopy(baseline)
        candidate[0]["identity"]["snapshot_sha256"] = SHA_B
        official = [{"game_id": "game-01", "game_date": "2026-03-01"}]

        with self.assertRaisesRegex(ValueError, "identity"):
            module.build_paired_cohort(
                baseline, candidate, official, phase="initial_validation"
            )

    def test_paired_cohort_rejects_omitted_products_and_forged_teams(self):
        module = _module(self)
        identity = {
            "snapshot_sha256": SHA_A,
            "source_sha256": [SHA_A],
            "feature_lineage_sha256": SHA_B,
            "source_reference_map_sha256": SHA_A,
            "config_sha256": SHA_C,
            "fitted_sha256": SHA_D,
            "game_id": "game-01",
            "game_date": "2026-03-01",
            "scheduled_first_pitch": "2026-03-01T18:30:00+09:00",
            "seed": 20260714,
            "home_team": "HOME",
            "away_team": "AWAY",
            "model_revision": "2.0",
        }
        baseline = [{
            "game_id": "game-01",
            "game_date": "2026-03-01",
            "identity": identity,
            "market_products": [{
                "product_id": "first_five_total",
                "line": 4.5,
                "priority_eligible_without_conversion": True,
            }],
            "handoff": [{"team_id": "HOME"}, {"team_id": "AWAY"}],
        }]
        official = [{
            "game_id": "game-01",
            "game_date": "2026-03-01",
            "home_team": "HOME",
            "away_team": "AWAY",
        }]
        omitted_products = deepcopy(baseline)
        omitted_products[0]["market_products"] = []
        forged_teams = deepcopy(baseline)
        forged_teams[0]["handoff"][1]["team_id"] = "FORGED"
        forged_identity = deepcopy(baseline)
        forged_identity[0]["identity"]["home_team"] = "FORGED"
        forged_baseline = deepcopy(forged_identity)
        changed_line = deepcopy(baseline)
        changed_line[0]["market_products"][0]["line"] = 5.5
        changed_priority = deepcopy(baseline)
        changed_priority[0]["active_components"] = ["run_conversion"]
        changed_priority[0]["market_products"][0][
            "priority_eligible_without_conversion"
        ] = False

        paired = module.build_paired_cohort(
            baseline, deepcopy(baseline), official, phase="initial_validation"
        )
        self.assertEqual(paired["included_game_ids"], ["game-01"])

        attacks = (
            (baseline, omitted_products),
            (baseline, forged_teams),
            (forged_baseline, forged_identity),
            (baseline, changed_line),
            (baseline, changed_priority),
        )
        for index, (base, candidate) in enumerate(attacks):
            with self.subTest(attack=index), self.assertRaisesRegex(
                ValueError, "product|team|identity"
            ):
                module.build_paired_cohort(
                    base, candidate, official, phase="initial_validation"
                )

    def test_chronological_blocks_use_exact_three_block_floors(self):
        module = _module(self)
        initial = [
            {"game_id": f"initial-{index:03d}", "game_date": "2026-03-01"}
            for index in range(100)
        ]
        replay = [
            {"game_id": f"replay-{index:03d}", "game_date": "2026-07-01"}
            for index in range(50)
        ]

        initial_blocks = module.chronological_blocks(
            initial, block_count=3, minimum_rows=30
        )
        replay_blocks = module.chronological_blocks(
            replay, block_count=3, minimum_rows=15
        )

        self.assertEqual([block["row_count"] for block in initial_blocks], [34, 33, 33])
        self.assertEqual([block["row_count"] for block in replay_blocks], [17, 17, 16])
        with self.assertRaisesRegex(ValueError, "floor"):
            module.chronological_blocks(
                replay[:44], block_count=3, minimum_rows=15
            )

    def test_paired_bootstrap_is_fixed_seed_game_level_and_exactly_2000(self):
        module = _module(self)
        rows = [
            {"game_id": "game-a", "baseline": 0.4, "candidate": 0.2},
            {"game_id": "game-a", "baseline": 0.8, "candidate": 0.7},
            {"game_id": "game-b", "baseline": 0.3, "candidate": 0.4},
        ]

        first = module.paired_bootstrap_interval(
            rows,
            baseline_key="baseline",
            candidate_key="candidate",
            seed=20260714,
            resamples=2000,
        )
        second = module.paired_bootstrap_interval(
            rows,
            baseline_key="baseline",
            candidate_key="candidate",
            seed=20260714,
            resamples=2000,
        )

        self.assertEqual(first, second)
        self.assertEqual(first["resamples"], 2000)
        self.assertEqual(first["confidence_level"], 0.95)
        self.assertEqual(first["interval"], "two_sided_percentile")
        self.assertAlmostEqual(first["point_estimate"], -1.0 / 15.0)
        with self.assertRaisesRegex(ValueError, "2,000"):
            module.paired_bootstrap_interval(
                rows,
                baseline_key="baseline",
                candidate_key="candidate",
                seed=20260714,
                resamples=1999,
            )

    def test_replay_variants_activate_only_their_pinned_component_set(self):
        module = _module(self)

        self.assertEqual(module.replay_variant_components("baseline"), ())
        self.assertEqual(module.replay_variant_components("first-five"), ("first_five",))
        self.assertEqual(module.replay_variant_components("handoff"), ("handoff",))
        self.assertEqual(
            module.replay_variant_components("run-conversion"),
            ("run_conversion",),
        )
        self.assertEqual(
            module.replay_variant_components("combined"),
            ("first_five", "handoff", "run_conversion"),
        )
        with self.assertRaisesRegex(ValueError, "variant"):
            module.replay_variant_components("first-five+handoff")

    def test_replay_compiler_revision_matches_live_runtime_lineage(self):
        module = _module(self)
        with patch.object(
            module, "_path_revision", return_value=COMMIT_A
        ) as revision:
            self.assertEqual(module._replay_compiler_revision(), COMMIT_A)

        self.assertEqual(revision.call_args.args[0].name, "live_pipeline.py")

    def test_conversion_baseline_eligibility_removes_only_conversion_blocks(self):
        module = _module(self)
        products = {
            "full_game_side": ({}, "side", "full_game"),
            "full_game_handicap": ({}, "handicap", "full_game"),
            "first_five_handicap": ({}, "handicap", "first_five"),
            "full_game_total": ({}, "total", "full_game"),
            "first_five_total": ({}, "total", "first_five"),
        }
        nonconversion_reasons = (
            "starter_survival_uncertainty_gate",
            "v1_v2_direction_disagreement",
            "linked_side_priority_ineligible",
            "first_five_total_calibration_pending",
            "new_future_guardrail",
        )
        conversion_reasons = (
            "run_conversion_gate_failed",
            "run_conversion_support_artifact_unavailable",
        )

        for product_id, (product, kind, segment) in products.items():
            for reason in nonconversion_reasons:
                with self.subTest(product=product_id, reason=reason):
                    block = {"kind": kind, "segment": segment, "reason": reason}
                    self.assertFalse(
                        module._priority_eligible_without_conversion(
                            product_id, product, [block]
                        )
                    )
            for reason in conversion_reasons:
                with self.subTest(product=product_id, reason=reason):
                    block = {"kind": kind, "segment": segment, "reason": reason}
                    self.assertTrue(
                        module._priority_eligible_without_conversion(
                            product_id, product, [block]
                        )
                    )
            other_segment = "first_five" if segment == "full_game" else "full_game"
            self.assertTrue(
                module._priority_eligible_without_conversion(
                    product_id,
                    product,
                    [{"kind": kind, "segment": other_segment, "reason": "new_future_guardrail"}],
                )
            )

    def test_replay_loader_recomputes_root_identity_and_closes_nested_contracts(self):
        module = _module(self)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "replay"
            row, manifest, frozen_root = _write_replay_publication(root)

            loaded = module.load_repeated_error_replay_root(
                root, frozen_pregame_root=frozen_root
            )

            self.assertEqual(loaded["rows"], [row])
            self.assertEqual(
                manifest["rows"][0]["game_date"], row["game_date"]
            )
            self.assertEqual(
                manifest["rows"][0]["scheduled_first_pitch"],
                row["scheduled_first_pitch"],
            )

        attacks = {
            "score unknown": lambda row: row["scores"].update({"unknown": 1}),
            "probability range": lambda row: row["market_products"][0]["probabilities"].update({"over": 1.2}),
            "probability unknown": lambda row: row["market_products"][0]["probabilities"].update({"unknown": 0.0}),
            "selected probability identity": lambda row: row["market_products"][0].update({"selected_probability": 0.5}),
            "identity source": lambda row: row["identity"].update({"source_sha256": [SHA_B]}),
            "scheduled date identity": lambda row: (
                row.update({"scheduled_first_pitch": "2026-07-22T18:30:00+09:00"}),
                row["identity"].update({
                    "scheduled_first_pitch": "2026-07-22T18:30:00+09:00"
                }),
            ),
            "lineage unknown": lambda row: row["feature_lineage"]["families"]["starter"].update({"unknown": True}),
            "self asserted evidence": lambda row: row["feature_lineage"][
                "families"
            ]["starter"]["sources"][0].update({"evidence_class": "hindsight_only"}),
            "compiler mismatch": lambda row: row["provenance"].update({"compiler_commit": COMMIT_B}),
            "handoff range": lambda row: row["handoff"][0].update({"expected_starter_outs": 28.0}),
        }
        for name, attack in attacks.items():
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp) / "replay"
                _row, _manifest, frozen_root = _write_replay_publication(
                    root, attack
                )
                with self.assertRaises(ValueError):
                    module.load_repeated_error_replay_root(
                        root, frozen_pregame_root=frozen_root
                    )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "replay"
            _row, manifest, frozen_root = _write_replay_publication(root)
            manifest["snapshot_identity_sha256"] = SHA_F
            manifest["sha256"] = _canonical_hash({
                key: value for key, value in manifest.items() if key != "sha256"
            })
            (root / "manifest.json").write_text(
                json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n"
            )
            with self.assertRaisesRegex(ValueError, "snapshot.*identity"):
                module.load_repeated_error_replay_root(
                    root, frozen_pregame_root=frozen_root
                )

        for name, game_ids in {
            "duplicate": ["missing-game", "missing-game"],
            "overlap": ["20260721-AWAY-HOME-01"],
        }.items():
            with self.subTest(exclusion_identity=name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp) / "replay"
                _row, manifest, frozen_root = _write_replay_publication(root)
                manifest["exclusions"] = [
                    {"game_id": game_id, "reason": "snapshot_manifest_invalid:ValueError"}
                    for game_id in game_ids
                ]
                manifest["excluded_n"] = len(game_ids)
                manifest["candidate_n"] = manifest["eligible_n"] + len(game_ids)
                manifest["sha256"] = _canonical_hash({
                    key: value for key, value in manifest.items() if key != "sha256"
                })
                (root / "manifest.json").write_text(
                    json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n"
                )
                with self.assertRaisesRegex(ValueError, "exclusion.*identity"):
                    module.load_repeated_error_replay_root(
                        root, frozen_pregame_root=frozen_root
                    )

    def test_replay_feature_lineage_uses_authoritative_family_allowlists(self):
        module = _module(self)
        families = (
            "starter", "offense", "bullpen", "handoff", "context", "market"
        )
        for family in families:
            with self.subTest(family=family), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp) / "replay"

                def inject_nonobvious_hindsight(row):
                    material = row["feature_lineage"]["families"][family][
                        "material"
                    ]
                    material["winning_club_code"] = "HOME"
                    _reseal_feature_lineage(row)

                _row, _manifest, frozen_root = _write_replay_publication(
                    root, inject_nonobvious_hindsight
                )

                with self.assertRaisesRegex(ValueError, "allowlist|feature"):
                    module.load_repeated_error_replay_root(
                        root, frozen_pregame_root=frozen_root
                    )

    def test_handoff_lineage_allows_every_nonnegative_eligible_player_index(self):
        module = _module(self)
        evidence = _handoff_evidence()["evidence"]
        evidence["eligible_bridge_relief_count"] = 4
        evidence["eligible_player_ids"] = ["rp-a", "rp-b", "rp-c", "rp-d"]

        for index in range(4):
            self.assertTrue(module._feature_field_allowed(
                "handoff", f"home.evidence.eligible_player_ids[{index}]"
            ))
        module._validate_handoff_source_evidence(
            evidence,
            pitch=datetime.fromisoformat("2026-07-21T18:30:00+09:00"),
        )

    def test_authoritative_snapshot_inventory_binds_invalid_memberships(self):
        module = _module(self)
        with tempfile.TemporaryDirectory() as tmp:
            replay_root = Path(tmp) / "replay"
            frozen_root, snapshot_sha256, _sources = (
                _write_authoritative_frozen_snapshot(replay_root)
            )
            (Path(tmp) / "frozen-sources" / "opaque-baseball.json").write_bytes(
                b"corrupt-after-freeze"
            )

            inventory = module._load_authoritative_frozen_snapshots(frozen_root)

        self.assertEqual(inventory["snapshots"], {})
        self.assertEqual(
            inventory["invalid_snapshots"][snapshot_sha256]["exclusions"],
            [{
                "game_id": "20260721-AWAY-HOME-01",
                "reason": "snapshot_manifest_invalid:ValueError",
            }],
        )
        self.assertEqual(
            inventory["game_ids"], ["20260721-AWAY-HOME-01"]
        )

    def test_replay_loader_accepts_only_bound_invalid_snapshot_exclusions(self):
        module = _module(self)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "replay"
            _row, manifest, frozen_root = _write_replay_publication(root)
            (Path(tmp) / "frozen-sources" / "opaque-baseball.json").write_bytes(
                b"corrupt-after-freeze"
            )
            (root / "rows.jsonl").write_bytes(b"")
            manifest["eligible_n"] = 0
            manifest["excluded_n"] = 1
            manifest["candidate_n"] = 1
            manifest["exclusions"] = [{
                "game_id": "20260721-AWAY-HOME-01",
                "reason": "snapshot_manifest_invalid:ValueError",
            }]
            manifest["rows"] = []
            manifest["rows_file_sha256"] = (
                "sha256:" + hashlib.sha256(b"").hexdigest()
            )
            manifest["snapshot_identity_sha256"] = _canonical_hash(
                {"identities": []}
            )
            manifest["sha256"] = _canonical_hash({
                key: value for key, value in manifest.items() if key != "sha256"
            })
            (root / "manifest.json").write_text(
                json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n"
            )

            loaded = module.load_repeated_error_replay_root(
                root, frozen_pregame_root=frozen_root
            )
            self.assertEqual(loaded["manifest"]["excluded_n"], 1)

            manifest["exclusions"][0]["game_id"] = "invented-game"
            manifest["sha256"] = _canonical_hash({
                key: value for key, value in manifest.items() if key != "sha256"
            })
            (root / "manifest.json").write_text(
                json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n"
            )
            with self.assertRaisesRegex(ValueError, "authoritative|membership"):
                module.load_repeated_error_replay_root(
                    root, frozen_pregame_root=frozen_root
                )

    def test_replay_writer_validates_stage_and_compares_existing_exact_bytes(self):
        module = _module(self)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "replay"
            row, manifest, frozen_root = _write_replay_publication(root)
            shutil.rmtree(root)
            invalid = deepcopy(row)
            invalid["scores"]["unknown"] = 1

            with self.assertRaises(ValueError):
                module._write_replay_root(
                    root,
                    manifest,
                    [invalid],
                    frozen_pregame_root=frozen_root,
                )
            self.assertFalse(root.exists())

            module._write_replay_root(
                root,
                manifest,
                [row],
                frozen_pregame_root=frozen_root,
            )
            conflicting = deepcopy(row)
            conflicting["scores"]["first_five_total_mean"] = 4.1
            conflicting["sha256"] = _canonical_hash({
                key: value for key, value in conflicting.items()
                if key != "sha256"
            })
            conflicting_bytes = json.dumps(
                conflicting, sort_keys=True, separators=(",", ":")
            ).encode() + b"\n"
            conflicting_manifest = deepcopy(manifest)
            conflicting_manifest["rows_file_sha256"] = (
                "sha256:" + hashlib.sha256(conflicting_bytes).hexdigest()
            )
            conflicting_manifest["rows"][0]["sha256"] = conflicting["sha256"]
            conflicting_manifest["sha256"] = _canonical_hash({
                key: value for key, value in conflicting_manifest.items()
                if key != "sha256"
            })
            with self.assertRaises(FileExistsError):
                module._write_replay_root(
                    root,
                    conflicting_manifest,
                    [conflicting],
                    frozen_pregame_root=frozen_root,
                )

    def test_replay_writer_concurrent_conflict_never_clobbers_winner(self):
        module = _module(self)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "replay"
            row, first_manifest, frozen_root = _write_replay_publication(root)
            shutil.rmtree(root)
            second_row = deepcopy(row)
            second_row["identity"]["seed"] = 20260715
            second_row["sha256"] = _canonical_hash({
                key: value for key, value in second_row.items() if key != "sha256"
            })
            second_bytes = json.dumps(
                second_row, sort_keys=True, separators=(",", ":")
            ).encode() + b"\n"
            second_manifest = deepcopy(first_manifest)
            second_manifest["seed"] = 20260715
            second_manifest["rows_file_sha256"] = (
                "sha256:" + hashlib.sha256(second_bytes).hexdigest()
            )
            second_manifest["snapshot_identity_sha256"] = _canonical_hash({
                "identities": [second_row["identity"]]
            })
            second_manifest["rows"][0]["sha256"] = second_row["sha256"]
            second_manifest["sha256"] = _canonical_hash({
                key: value for key, value in second_manifest.items()
                if key != "sha256"
            })
            barrier = Barrier(2)
            noreplace = module._native_noreplace_directory

            def synchronized_noreplace(parent_fd, source, target):
                barrier.wait(timeout=5)
                return noreplace(parent_fd, source, target)

            def publish(arguments):
                manifest, rows = arguments
                try:
                    module._write_replay_root(
                        root,
                        manifest,
                        rows,
                        frozen_pregame_root=frozen_root,
                    )
                    return "written"
                except FileExistsError:
                    return "conflict"

            with patch.object(
                module,
                "_native_noreplace_directory",
                synchronized_noreplace,
            ):
                with ThreadPoolExecutor(max_workers=2) as executor:
                    outcomes = list(executor.map(
                        publish,
                        ((first_manifest, [row]), (second_manifest, [second_row])),
                    ))

            self.assertEqual(sorted(outcomes), ["conflict", "written"])
            loaded = module.load_repeated_error_replay_root(
                root, frozen_pregame_root=frozen_root
            )
            self.assertIn(loaded["manifest"]["seed"], (20260714, 20260715))

    def test_replay_writer_never_replaces_a_concurrently_created_destination(self):
        module = _module(self)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "replay"
            row, manifest, frozen_root = _write_replay_publication(root)
            shutil.rmtree(root)
            noreplace = module._native_noreplace_directory
            created = False

            def create_destination_before_noreplace(parent_fd, source, target):
                nonlocal created
                if not created:
                    root.mkdir()
                    created = True
                return noreplace(parent_fd, source, target)

            with patch.object(
                module,
                "_native_noreplace_directory",
                side_effect=create_destination_before_noreplace,
            ):
                with self.assertRaises(FileExistsError):
                    module._write_replay_root(
                        root,
                        manifest,
                        [row],
                        frozen_pregame_root=frozen_root,
                    )

            self.assertTrue(created)
            self.assertEqual(list(root.iterdir()), [])

    def test_replay_writer_rejects_symlinked_parent_components(self):
        module = _module(self)
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            seed_root = base / "seed"
            row, manifest, frozen_root = _write_replay_publication(seed_root)
            shutil.rmtree(seed_root)
            outside = base / "outside"
            outside.mkdir()
            linked_parent = base / "linked-parent"
            linked_parent.symlink_to(outside, target_is_directory=True)

            with self.assertRaises((OSError, ValueError, FileExistsError)):
                module._write_replay_root(
                    linked_parent / "replay",
                    manifest,
                    [row],
                    frozen_pregame_root=frozen_root,
                )

            self.assertFalse((outside / "replay").exists())

    def test_replay_writer_rejects_symlink_and_nondirectory_destinations(self):
        module = _module(self)
        for kind in ("symlink", "file"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                seed_root = base / "seed"
                row, manifest, frozen_root = _write_replay_publication(seed_root)
                shutil.rmtree(seed_root)
                output = base / "replay"
                if kind == "symlink":
                    target = base / "outside"
                    target.mkdir()
                    output.symlink_to(target, target_is_directory=True)
                else:
                    output.write_bytes(b"not a replay directory")

                with self.assertRaises((OSError, ValueError, FileExistsError)):
                    module._write_replay_root(
                        output,
                        manifest,
                        [row],
                        frozen_pregame_root=frozen_root,
                    )

    def test_native_replay_noreplace_uses_darwin_and_linux_descriptor_apis(self):
        module = _module(self)

        class FakeRename:
            argtypes = None
            restype = None

            def __init__(self, result, error_number=0):
                self.result = result
                self.error_number = error_number
                self.calls = []

            def __call__(self, *arguments):
                self.calls.append(arguments)
                ctypes.set_errno(self.error_number)
                return self.result

        darwin_rename = FakeRename(-1, errno.EEXIST)
        darwin_libc = type("DarwinLibc", (), {"renameatx_np": darwin_rename})()
        with (
            patch.object(sys, "platform", "darwin"),
            patch.object(ctypes, "CDLL", return_value=darwin_libc),
            self.assertRaises(FileExistsError),
        ):
            module._native_noreplace_directory(17, "staging", "replay")
        self.assertEqual(
            darwin_rename.calls,
            [(17, b"staging", 17, b"replay", module._RENAME_EXCL)],
        )

        linux_rename = FakeRename(0)
        linux_libc = type("LinuxLibc", (), {"renameat2": linux_rename})()
        with (
            patch.object(sys, "platform", "linux"),
            patch.object(ctypes, "CDLL", return_value=linux_libc),
        ):
            module._native_noreplace_directory(23, "staging", "replay")
        self.assertEqual(
            linux_rename.calls,
            [(23, b"staging", 23, b"replay", module._RENAME_NOREPLACE)],
        )

        with patch.object(sys, "platform", "win32"):
            with self.assertRaisesRegex(OSError, "unsupported"):
                module._native_noreplace_directory(29, "staging", "replay")

    def test_replay_loader_rejects_fully_resealed_real_postgame_hash_substitution(self):
        module = _module(self)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "replay"
            postgame_bytes = json.dumps(
                {
                    "schema_version": "kbo-postgame-review.v1",
                    "game_date": "2026-07-21",
                    "audit_record_status": "FINAL",
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
            postgame_path = Path(tmp) / "official-postgame.json"
            postgame_path.write_bytes(postgame_bytes)
            postgame_hash = "sha256:" + hashlib.sha256(postgame_bytes).hexdigest()

            def relabel_postgame_hash(row):
                source_id = row["feature_lineage"]["families"]["starter"][
                    "sources"
                ][0]["source_id"]
                for family in row["feature_lineage"]["families"].values():
                    for source in family["sources"]:
                        if source["source_id"] == source_id:
                            source["source_sha256"] = postgame_hash
                references = row["provenance"][
                    "authoritative_source_references"
                ]
                next(
                    source for source in references
                    if source["source_id"] == source_id
                )["source_sha256"] = postgame_hash
                source_hashes = sorted({
                    source["source_sha256"] for source in references
                })
                row["source_sha256"] = source_hashes
                row["identity"]["source_sha256"] = source_hashes
                row["identity"]["source_reference_map_sha256"] = (
                    _canonical_hash({"references": references})
                )
                _reseal_feature_lineage(row)

            _row, _manifest, frozen_root = _write_replay_publication(
                root, relabel_postgame_hash
            )
            with self.assertRaisesRegex(
                ValueError, "authoritative|snapshot|source"
            ):
                module.load_repeated_error_replay_root(
                    root, frozen_pregame_root=frozen_root
                )

    def test_resigned_replay_rejects_empty_products_and_forged_teams(self):
        module = _module(self)
        attacks = {
            "empty products": lambda row: row.update({"market_products": []}),
            "forged handoff team": lambda row: row["handoff"][1].update(
                {"team_id": "FORGED"}
            ),
        }
        for name, attack in attacks.items():
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp) / "replay"
                _row, _manifest, frozen_root = _write_replay_publication(
                    root, attack
                )

                with self.assertRaisesRegex(ValueError, "product|team"):
                    module.load_repeated_error_replay_root(
                        root, frozen_pregame_root=frozen_root
                    )

    def test_replay_handicap_preserves_raw_probability_and_displayed_line(self):
        module = _module(self)
        market = {
            "products": {
                "full_game_handicap": {
                    "available": True,
                    "team_id": "HOME",
                    "line": -1.5,
                    "probabilities": {"cover": 0.399999, "no_cover": 0.600001},
                    "displayed_selection": {
                        "team_id": "AWAY",
                        "line": 1.5,
                        "selection_probability": 0.6000006,
                    },
                },
            },
            "priority_blocks": [],
        }

        products = module._replay_market_products(market, {})

        self.assertEqual(products[0]["selected_event"], "AWAY")
        self.assertEqual(products[0]["selected_probability"], 0.6000006)
        self.assertEqual(products[0]["line"], 1.5)
        module._validate_replay_market_products(
            products, home_team="HOME", away_team="AWAY"
        )

    def test_replay_loader_rejects_duplicate_keys_and_nonfinite_numbers(self):
        module = _module(self)
        attacks = {
            "duplicate": lambda row: json.dumps(
                row, allow_nan=False, sort_keys=True, separators=(",", ":")
            ).replace('"scores":{', '"scores":{"first_five_total_mean":3.0,', 1).encode(),
            "nonfinite": lambda row: json.dumps(
                {
                    **row,
                    "scores": {
                        **row["scores"],
                        "first_five_total_mean": float("nan"),
                    },
                },
                allow_nan=True,
                sort_keys=True,
                separators=(",", ":"),
            ).encode(),
        }
        for name, raw in attacks.items():
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp) / "replay"
                _row, _manifest, frozen_root = _write_replay_publication(
                    root, raw_row=raw
                )
                with self.assertRaisesRegex(ValueError, "duplicate|malformed|non-finite"):
                    module.load_repeated_error_replay_root(
                        root, frozen_pregame_root=frozen_root
                    )

    def test_snapshot_failure_expands_checksum_bound_slate_game_ids(self):
        module = _module(self)
        with tempfile.TemporaryDirectory() as tmp:
            repository_root = Path(tmp)
            pregame_root = repository_root / "data" / "pregame"
            manifest_root = pregame_root / "2026-07-21" / "final" / "v2-input"
            source_path = (
                repository_root
                / "cache"
                / "pregame"
                / "2026-07-21"
                / "final-v2-input"
                / "final-snapshot.json"
            )
            manifest_root.mkdir(parents=True)
            source_path.parent.mkdir(parents=True)
            final = {
                "game_date": "2026-07-21",
                "games": [
                    {"game_id": f"game-{index}"}
                    for index in range(3)
                ],
            }
            final_bytes = json.dumps(
                final, sort_keys=True, separators=(",", ":")
            ).encode()
            source_path.write_bytes(final_bytes)
            manifest = {
                "game_date": "2026-07-21",
                "sources": [{
                    "source_id": "opaque-final",
                    "kind": "final_snapshot",
                    "path": (
                        "cache/pregame/2026-07-21/final-v2-input/"
                        "final-snapshot.json"
                    ),
                    "sha256": "sha256:" + hashlib.sha256(final_bytes).hexdigest(),
                }],
            }
            manifest_bytes = json.dumps(
                manifest, sort_keys=True, separators=(",", ":")
            ).encode()

            exclusions = module._snapshot_failure_exclusions(
                manifest_bytes,
                (
                    module._replay_repository_root(pregame_root),
                    manifest_root,
                ),
                reason="snapshot_manifest_invalid:ValueError",
            )

        self.assertEqual(
            [row["game_id"] for row in exclusions],
            ["game-0", "game-1", "game-2"],
        )

    def test_snapshot_failure_supports_manifest_relative_frozen_sources(self):
        module = _module(self)
        with tempfile.TemporaryDirectory() as tmp:
            repository_root = Path(tmp)
            manifest_root = (
                repository_root
                / "data"
                / "pregame"
                / "2026-07-24"
                / "final"
                / "v2-input"
            )
            manifest_root.mkdir(parents=True)
            final_bytes = json.dumps(
                {"games": [{"game_id": "local-game"}]},
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
            (manifest_root / "final-snapshot.json").write_bytes(final_bytes)
            manifest_bytes = json.dumps({
                "sources": [{
                    "kind": "final_snapshot",
                    "path": "final-snapshot.json",
                    "sha256": "sha256:" + hashlib.sha256(final_bytes).hexdigest(),
                }],
            }).encode()

            exclusions = module._snapshot_failure_exclusions(
                manifest_bytes,
                (repository_root, manifest_root),
                reason="snapshot_manifest_invalid:ValueError",
            )

        self.assertEqual(exclusions, [{
            "game_id": "local-game",
            "reason": "snapshot_manifest_invalid:ValueError",
        }])

    def test_v2_reader_requires_authoritative_current_lineage(self):
        module = _module(self)
        with self.assertRaisesRegex(ValueError, "authoritative current"):
            module.normalize_live_game_artifact(v2_game_artifact())

        forged = v2_game_artifact()
        proof = forged["priority_context"]["calibration_lifecycle"]
        manifest = proof["acceptance_manifest"]
        forged_commit = "0" * 40
        manifest["compiler_commit"] = forged_commit
        _seal(manifest)
        proof["acceptance_sha256"] = manifest["sha256"]
        proof["expected_lineage"]["compiler_commit"] = forged_commit
        forged["calibration_lineage"]["acceptance_sha256"] = manifest[
            "sha256"
        ]

        if "expected_lineage" not in __import__("inspect").signature(
            module.normalize_live_game_artifact
        ).parameters:
            self.fail("v2 reader has no authoritative expected-lineage boundary")
        with self.assertRaisesRegex(ValueError, "compiler_commit"):
            module.normalize_live_game_artifact(
                forged,
                expected_lineage=expected_lineage(),
                max_age_days=30,
            )

    def test_approval_rejects_stale_and_preacceptance_timestamps(self):
        module = _module(self)
        accepted = acceptance_manifest()
        stale = approval_manifest(accepted["sha256"])
        stale["created_at"] = "2020-01-01T00:00:00+09:00"
        _seal(stale)
        preacceptance = approval_manifest(accepted["sha256"])
        preacceptance["created_at"] = "2026-07-21T16:59:59+09:00"
        _seal(preacceptance)

        for approval, reason in (
            (stale, "stale"),
            (preacceptance, "predate"),
        ):
            with self.subTest(reason=reason):
                with self.assertRaisesRegex(ValueError, reason):
                    module.resolve_calibration_lifecycle(
                        acceptance=accepted,
                        approval=approval,
                        expected=expected_lineage(),
                        scheduled_first_pitch=(
                            "2026-07-21T18:30:00+09:00"
                        ),
                        max_age_days=30,
                    )

    def test_v2_reader_rejects_unknown_handoff_nested_evidence(self):
        module = _module(self)
        cases = []
        unexpected = v2_game_artifact()
        unexpected["calibration_evidence"]["handoff"]["home"][
            "evidence"
        ] = {"unexpected": True}
        cases.append(unexpected)
        missing = v2_game_artifact()
        missing["calibration_evidence"]["handoff"]["home"][
            "evidence"
        ].pop("candidate_pair")
        cases.append(missing)
        boolean = v2_game_artifact()
        boolean["calibration_evidence"]["handoff"]["home"][
            "evidence"
        ]["completed_innings"] = True
        cases.append(boolean)
        out_of_range = v2_game_artifact()
        out_of_range["calibration_evidence"]["handoff"]["home"][
            "evidence"
        ]["base_bridge_mean_runs"] = 31.0
        cases.append(out_of_range)

        for artifact in cases:
            with self.subTest(artifact=artifact):
                with self.assertRaisesRegex(ValueError, "handoff.*evidence|handoff"):
                    module.normalize_live_game_artifact(
                        artifact,
                        expected_lineage=expected_lineage(),
                        max_age_days=30,
                    )

    def test_v2_reader_wraps_enormous_handoff_numeric_as_value_error(self):
        module = _module(self)
        artifact = v2_game_artifact()
        artifact["calibration_evidence"]["handoff"]["home"]["evidence"][
            "base_bridge_mean_runs"
        ] = 10**10000

        with self.assertRaisesRegex(ValueError, "base_bridge_mean_runs"):
            _normalize_v2(module, artifact)

    def test_v2_reader_rejects_enormous_max_age_as_value_error(self):
        module = _module(self)

        with self.assertRaisesRegex(ValueError, "max_age_days"):
            module.normalize_live_game_artifact(
                v2_game_artifact(),
                expected_lineage=expected_lineage(),
                max_age_days=10**20,
            )

    def test_component_decisions_advance_independently(self):
        module = _module(self)
        manifest = acceptance_manifest()

        lifecycle = module.resolve_calibration_lifecycle(
            acceptance=manifest,
            approval=None,
            expected=expected_lineage(),
        )

        self.assertEqual(lifecycle["states"], {
            "first_five": "replay_accepted",
            "handoff": "legacy_uncalibrated",
            "run_conversion": "legacy_uncalibrated",
        })
        self.assertEqual(lifecycle["combined_replay_decision"], "deferred")
        self.assertEqual(lifecycle["acceptance_sha256"], manifest["sha256"])

    def test_embedded_evaluation_metrics_are_bound_to_decision_hashes(self):
        module = _module(self)
        manifest = acceptance_manifest()

        module.validate_acceptance_manifest(
            manifest,
            expected=expected_lineage(),
        )

        forged = deepcopy(manifest)
        forged["evaluation"]["metrics"]["first_five"]["forged"] = True
        forged = _seal(forged)
        with self.assertRaisesRegex(ValueError, "metrics|fields"):
            module.validate_acceptance_manifest(
                forged,
                expected=expected_lineage(),
            )

        wrong_sources = deepcopy(manifest)
        wrong_sources["official_result_sha256"] = [SHA_C]
        wrong_sources = _seal(wrong_sources)
        with self.assertRaisesRegex(ValueError, "official_result_sha256"):
            module.validate_acceptance_manifest(
                wrong_sources,
                expected=expected_lineage(),
            )

    def test_resigned_first_five_blocks_cannot_substitute_cohort_rows(self):
        module = _module(self)
        for name, replacement in (
            ("disjoint", "forged-score-row"),
            ("substitution", "initial-099"),
        ):
            with self.subTest(name=name):
                manifest = acceptance_manifest()
                phase = manifest["evaluation"]["metrics"]["first_five"][
                    "phases"
                ]["initial_validation"]
                block = phase["blocks"][0]
                replacement_identity = {
                    "game_id": replacement,
                    "game_date": "2026-03-01",
                    "baseline_row_sha256": _replay_row_hash(
                        "baseline", replacement
                    ),
                    "candidate_row_sha256": _replay_row_hash(
                        "first-five", replacement
                    ),
                }
                phase["score_row_identities"][0] = replacement_identity
                phase["market_row_identities"][0] = {
                    **replacement_identity,
                    "product_id": "first_five_total",
                }
                block["score_row_identities"][0] = replacement_identity
                block["market_row_identities"][0] = {
                    **replacement_identity,
                    "product_id": "first_five_total",
                }
                block["game_ids"][0] = replacement
                block["start"]["game_id"] = replacement
                _resign_component_metrics(manifest, "first_five")

                with self.assertRaisesRegex(
                    ValueError, "cohort|metric|partition|replay"
                ):
                    module.validate_acceptance_manifest(
                        manifest, expected=expected_lineage()
                    )

    def test_resigned_phase_metric_dates_must_match_replay_and_official_roots(self):
        module = _module(self)
        for component in ("first_five", "handoff", "run_conversion"):
            with self.subTest(component=component):
                manifest = acceptance_manifest(
                    first_five="passed",
                    handoff="passed",
                    run_conversion="passed",
                )
                phase = manifest["evaluation"]["metrics"][component][
                    "phases"
                ]["initial_validation"]
                if component == "first_five":
                    for identity in phase["score_row_identities"]:
                        identity["game_date"] = "2026-03-02"
                    for identity in phase["market_row_identities"]:
                        identity["game_date"] = "2026-03-02"
                    for block in phase["blocks"]:
                        block["start"]["game_date"] = "2026-03-02"
                        block["end"]["game_date"] = "2026-03-02"
                else:
                    for population in phase["population_identities"].values():
                        for identity in population:
                            identity["game_date"] = "2026-03-02"
                _resign_component_metrics(manifest, component)

                with self.assertRaisesRegex(
                    ValueError, "date|official|phase|replay"
                ):
                    module.validate_acceptance_manifest(
                        manifest, expected=expected_lineage()
                    )

    def test_resigned_phase_populations_must_be_disjoint(self):
        module = _module(self)
        manifest = acceptance_manifest()
        report = manifest["evaluation"]["metrics"]["first_five"]
        frozen = _first_five_phase("frozen_replay", passed=True)
        replacements = {
            f"replay-{index:03d}": f"initial-{index:03d}"
            for index in range(50)
        }
        for identity in frozen["score_row_identities"]:
            game_id = replacements[identity["game_id"]]
            identity["game_id"] = game_id
            identity["baseline_row_sha256"] = _replay_row_hash(
                "baseline", game_id
            )
            identity["candidate_row_sha256"] = _replay_row_hash(
                "first-five", game_id
            )
        for identity in frozen["market_row_identities"]:
            game_id = replacements[identity["game_id"]]
            identity["game_id"] = game_id
            identity["baseline_row_sha256"] = _replay_row_hash(
                "baseline", game_id
            )
            identity["candidate_row_sha256"] = _replay_row_hash(
                "first-five", game_id
            )
        for block in frozen["blocks"]:
            block["game_ids"] = [
                replacements[game_id] for game_id in block["game_ids"]
            ]
            block["start"]["game_id"] = replacements[
                block["start"]["game_id"]
            ]
            block["end"]["game_id"] = replacements[
                block["end"]["game_id"]
            ]
        report["phases"]["frozen_replay"] = frozen
        cohort = _cohort("frozen_replay", 50)
        overlapping_ids = [f"initial-{index:03d}" for index in range(50)]
        cohort["available_game_ids"] = overlapping_ids
        cohort["included_game_ids"] = overlapping_ids
        cohort["cohort_sha256"] = _canonical_hash({
            "phase": "frozen_replay",
            "available_game_ids": overlapping_ids,
            "included_game_ids": overlapping_ids,
            "exclusions": [],
        })
        manifest["evaluation"]["cohorts"]["first_five"][
            "frozen_replay"
        ] = cohort
        manifest["cohort_sha256"] = _canonical_hash(
            manifest["evaluation"]["cohorts"]
        )
        _resign_component_metrics(manifest, "first_five")

        with self.assertRaisesRegex(ValueError, "phase|date|official"):
            module.validate_acceptance_manifest(
                manifest, expected={
                    **expected_lineage(),
                    "cohort_sha256": manifest["cohort_sha256"],
                },
            )

    def test_resigned_implementation_revision_cannot_advance_lifecycle(self):
        module = _module(self)
        manifest = acceptance_manifest()
        manifest["implementation_revision"] = "9" * 40
        manifest["evaluation"]["implementation_revision"] = "9" * 40
        _seal(manifest)

        with self.assertRaisesRegex(ValueError, "implementation_revision"):
            module.resolve_calibration_lifecycle(
                acceptance=manifest,
                approval=None,
                expected=expected_lineage(),
            )

    def test_acceptance_separates_official_results_from_live_pregame_lineage(self):
        module = _module(self)
        manifest = acceptance_manifest()
        manifest["official_result_sha256"] = [SHA_C, SHA_D]
        official = manifest["evaluation"]["official_result_lineage"]
        official["publication_sha256"] = [SHA_C, SHA_D]
        official["publications"][0]["publication_sha256"] = SHA_C
        official["publications"][1]["publication_sha256"] = SHA_D
        _seal(manifest)
        expected = expected_lineage()
        expected["official_result_sha256"] = [SHA_C, SHA_D]

        validated = module.validate_acceptance_manifest(
            manifest,
            expected=expected,
        )

        self.assertEqual(validated["official_result_sha256"], [SHA_C, SHA_D])
        self.assertEqual(expected["source_sha256"], [SHA_A, SHA_B])

    def test_official_exclusions_are_closed_and_bound_to_publication_identity(self):
        module = _module(self)
        manifest = acceptance_manifest()
        lineage = manifest["evaluation"]["official_result_lineage"]
        lineage["publications"][0]["excluded_game_ids"] = ["excluded-game-001"]
        lineage["excluded_games"] = [{
            "game_date": "2026-03-01",
            "game_id": "excluded-game-001",
            "publication_sha256": SHA_E,
            "reason": "official_status_not_final",
        }]
        lineage["excluded_game_count"] = 1
        valid = _seal(manifest)
        module.validate_acceptance_manifest(valid, expected=expected_lineage())

        attacks = {
            "missing identity": lambda value: value["evaluation"][
                "official_result_lineage"
            ]["excluded_games"].clear(),
            "wrong reason": lambda value: value["evaluation"][
                "official_result_lineage"
            ]["excluded_games"][0].update({"reason": "checksum_missing"}),
            "wrong count": lambda value: value["evaluation"][
                "official_result_lineage"
            ].update({"excluded_game_count": 0}),
            "wrong publication": lambda value: value["evaluation"][
                "official_result_lineage"
            ]["excluded_games"][0].update({"publication_sha256": SHA_C}),
        }
        for name, attack in attacks.items():
            with self.subTest(name=name):
                forged = deepcopy(valid)
                attack(forged)
                _seal(forged)
                with self.assertRaises(ValueError):
                    module.validate_acceptance_manifest(
                        forged, expected=expected_lineage()
                    )

    def test_resigned_minimal_passing_evaluation_cannot_advance_lifecycle(self):
        module = _module(self)
        manifest = acceptance_manifest()
        manifest["evaluation"] = {
            "metrics": manifest["evaluation"]["metrics"],
            "official_result_lineage": manifest["evaluation"][
                "official_result_lineage"
            ],
        }
        _seal(manifest)

        with self.assertRaisesRegex(ValueError, "evaluation|first_five"):
            module.resolve_calibration_lifecycle(
                acceptance=manifest,
                approval=None,
                expected=expected_lineage(),
            )

    def test_resigned_passing_report_recomputes_every_mandatory_gate(self):
        module = _module(self)
        attacks = {
            "missing metric": lambda report: report["phases"]["initial_validation"]["metrics"].pop("five_bin_ece"),
            "missing interval": lambda report: report["phases"]["initial_validation"]["metrics"]["first_five_mae_delta"].pop("interval"),
            "false bias gate": lambda report: report["phases"]["initial_validation"]["metrics"]["signed_bias"].update({"candidate": 2.0}),
            "false floor": lambda report: report["phases"]["initial_validation"]["floor_gate"].update({"actual_score_rows": 0}),
        }
        for name, attack in attacks.items():
            with self.subTest(name=name):
                manifest = acceptance_manifest(
                    first_five="passed",
                    handoff="passed",
                    run_conversion="passed",
                )
                attack(manifest["evaluation"]["metrics"]["first_five"])
                _resign_component_metrics(manifest, "first_five")
                with self.assertRaises(ValueError):
                    module.validate_acceptance_manifest(
                        manifest, expected=expected_lineage()
                    )

        handoff = acceptance_manifest(
            first_five="passed", handoff="passed", run_conversion="passed"
        )
        handoff_report = handoff["evaluation"]["metrics"]["handoff"]
        handoff_report["phases"]["initial_validation"]["metrics"][
            "q90_coverage"
        ] = 0.50
        _resign_component_metrics(handoff, "handoff")
        with self.assertRaises(ValueError):
            module.validate_acceptance_manifest(
                handoff, expected=expected_lineage()
            )

        conversion = acceptance_manifest(
            first_five="passed", handoff="passed", run_conversion="passed"
        )
        conversion_report = conversion["evaluation"]["metrics"][
            "run_conversion"
        ]
        conversion_report["phases"]["initial_validation"]["gates"][
            "retention"
        ]["passed"] = None
        _resign_component_metrics(conversion, "run_conversion")
        with self.assertRaises(ValueError):
            module.validate_acceptance_manifest(
                conversion, expected=expected_lineage()
            )

    def test_resigned_reports_cannot_detach_status_or_gate_evidence(self):
        module = _module(self)

        status = acceptance_manifest()
        status["evaluation"]["metrics"]["first_five"]["status"] = "deferred"
        status["decisions"]["first_five"]["status"] = "deferred"
        status["evaluation"]["lifecycle"]["first_five"] = "legacy_uncalibrated"
        _resign_component_metrics(status, "first_five")

        unknown = acceptance_manifest()
        unknown_gate = unknown["evaluation"]["metrics"]["first_five"]["phases"][
            "initial_validation"
        ]["gates"]["absolute_signed_bias"]
        unknown_gate["forged_evidence"] = True
        _resign_component_metrics(unknown, "first_five")

        detached = acceptance_manifest()
        detached_gate = detached["evaluation"]["metrics"]["first_five"]["gates"][
            "candidate_specific_exclusion"
        ]["initial_validation"]
        detached_gate["actual"] = 0.10
        _resign_component_metrics(detached, "first_five")

        for name, manifest in (
            ("status", status),
            ("unknown gate evidence", unknown),
            ("detached exclusion gate", detached),
        ):
            with self.subTest(name=name), self.assertRaises(ValueError):
                module.validate_acceptance_manifest(
                    manifest, expected=expected_lineage()
                )

    def test_resigned_intervals_must_match_exact_metric_denominators(self):
        module = _module(self)
        first_five = acceptance_manifest()
        first_five_interval = first_five["evaluation"]["metrics"]["first_five"][
            "phases"
        ]["initial_validation"]["metrics"]["first_five_mae_delta"]["interval"]
        first_five_interval["row_count"] += 1
        _resign_component_metrics(first_five, "first_five")

        conversion = acceptance_manifest(
            first_five="passed", handoff="passed", run_conversion="passed"
        )
        selective_interval = conversion["evaluation"]["metrics"]["run_conversion"][
            "phases"
        ]["initial_validation"]["metrics"]["selective_brier_delta"]["interval"]
        selective_interval.pop("effective_resamples")
        _resign_component_metrics(conversion, "run_conversion")

        for name, manifest in (
            ("row count", first_five),
            ("effective resamples", conversion),
        ):
            with self.subTest(name=name), self.assertRaises(ValueError):
                module.validate_acceptance_manifest(
                    manifest, expected=expected_lineage()
                )

    def test_resigned_phase_counts_and_zero_comparisons_cannot_detach_from_replay(self):
        module = _module(self)
        handoff = acceptance_manifest(
            first_five="passed", handoff="passed", run_conversion="passed"
        )
        report = handoff["evaluation"]["metrics"]["handoff"]
        phase = report["phases"]["initial_validation"]
        phase["denominators"].update({
            "candidate_rows": 1000,
            "early_exit_games": 1000,
            "early_exit_rows": 1000,
        })
        phase["metrics"]["bridge_mae_delta"] = _loss(
            row_count=1000, game_count=1000
        )
        report["gates"]["late_draw_byte_identity"]["compared_rows"] = 1020
        _resign_component_metrics(handoff, "handoff")

        conversion = acceptance_manifest(
            first_five="passed", handoff="passed", run_conversion="passed"
        )
        conversion_gates = conversion["evaluation"]["metrics"][
            "run_conversion"
        ]["gates"]
        for name in (
            "raw_probability_byte_identity",
            "per_product_brier_byte_identity",
        ):
            conversion_gates[name].update({
                "passed": True,
                "compared_rows": 0,
                "mismatch_rows": 0,
            })
        _resign_component_metrics(conversion, "run_conversion")

        for name, manifest in (
            ("1000-row handoff", handoff),
            ("zero-comparison conversion", conversion),
        ):
            with self.subTest(name=name), self.assertRaises(ValueError):
                module.validate_acceptance_manifest(
                    manifest, expected=expected_lineage()
                )

    def test_combined_report_recursively_validates_component_metrics(self):
        module = _module(self)
        manifest = combined_acceptance_manifest()
        expected = expected_lineage()
        expected["cohort_sha256"] = manifest["cohort_sha256"]
        module.validate_acceptance_manifest(manifest, expected=expected)

        manifest["evaluation"]["metrics"]["combined"]["component_metrics"][
            "handoff"
        ]["phases"]["frozen_replay"]["metrics"].pop("q90_coverage")
        manifest["decisions"]["combined"]["metrics_sha256"] = _canonical_hash(
            manifest["evaluation"]["metrics"]["combined"]
        )
        _seal(manifest)

        with self.assertRaises(ValueError):
            module.validate_acceptance_manifest(manifest, expected=expected)

    def test_shadow_monitoring_requires_separate_explicit_approval(self):
        module = _module(self)
        manifest = acceptance_manifest()

        replay_only = module.resolve_calibration_lifecycle(
            acceptance=manifest,
            approval=None,
            expected=expected_lineage(),
        )
        approved = module.resolve_calibration_lifecycle(
            acceptance=manifest,
            approval=approval_manifest(manifest["sha256"]),
            expected=expected_lineage(),
        )

        self.assertEqual(replay_only["states"]["first_five"], "replay_accepted")
        self.assertEqual(approved["states"]["first_five"], "shadow_monitoring")

    def test_approval_can_clear_only_first_five_with_exact_user_marker(self):
        module = _module(self)
        manifest = acceptance_manifest(
            first_five="passed", handoff="passed", run_conversion="passed"
        )
        wrong_component = approval_manifest(manifest["sha256"])
        wrong_component["approved_components"] = ["handoff"]
        _seal(wrong_component)
        forged_actor = approval_manifest(manifest["sha256"])
        forged_actor["approved_by"] = "attacker"
        _seal(forged_actor)

        for approval in (wrong_component, forged_actor):
            with self.subTest(approval=approval):
                with self.assertRaises(ValueError):
                    module.resolve_calibration_lifecycle(
                        acceptance=manifest,
                        approval=approval,
                        expected=expected_lineage(),
                    )

    def test_every_acceptance_lineage_binding_and_checksum_is_forgery_safe(self):
        module = _module(self)
        fields = (
            "config_sha256",
            "baseline_sha256",
            "cohort_sha256",
            "compiler_commit",
            "simulator_commit",
            "model_revision",
            "evaluator_schema_version",
        )
        for field in fields:
            with self.subTest(field=field):
                forged = acceptance_manifest()
                forged[field] = "forged"
                _seal(forged)
                with self.assertRaisesRegex(ValueError, field):
                    module.validate_acceptance_manifest(
                        forged, expected=expected_lineage()
                    )

        forged = acceptance_manifest()
        forged["decisions"]["first_five"]["artifact_sha256"] = SHA_F
        _seal(forged)
        with self.assertRaisesRegex(ValueError, "first_five"):
            module.validate_acceptance_manifest(
                forged, expected=expected_lineage()
            )

        forged = acceptance_manifest()
        forged["sha256"] = SHA_F
        with self.assertRaisesRegex(ValueError, "checksum"):
            module.validate_acceptance_manifest(
                forged, expected=expected_lineage()
            )

    def test_acceptance_and_approval_are_closed_strict_finite_contracts(self):
        module = _module(self)
        cases = []
        unknown = acceptance_manifest()
        unknown["unknown"] = 1
        cases.append(unknown)
        boolean = acceptance_manifest()
        boolean["decisions"]["first_five"]["metrics_sha256"] = True
        _seal(boolean)
        cases.append(boolean)
        nonfinite = acceptance_manifest()
        nonfinite["decisions"]["first_five"]["metrics_sha256"] = math.inf
        cases.append(nonfinite)
        for manifest in cases:
            with self.subTest(manifest=manifest):
                with self.assertRaises(ValueError):
                    module.validate_acceptance_manifest(
                        manifest, expected=expected_lineage()
                    )

        accepted = acceptance_manifest()
        approval = approval_manifest(SHA_F)
        with self.assertRaisesRegex(ValueError, "acceptance_sha256"):
            module.validate_approval_manifest(
                approval,
                acceptance_sha256=accepted["sha256"],
                acceptance_created_at=accepted["created_at"],
            )

    def test_promotion_is_only_a_delegated_explicit_policy_result(self):
        module = _module(self)
        manifest = acceptance_manifest(
            handoff="passed", run_conversion="passed"
        )

        lifecycle = module.resolve_calibration_lifecycle(
            acceptance=manifest,
            approval=approval_manifest(manifest["sha256"]),
            expected=expected_lineage(),
            promotion_eligible={"first_five": True},
        )

        self.assertEqual(lifecycle["states"]["first_five"], "promotion_eligible")
        self.assertEqual(lifecycle["states"]["handoff"], "replay_accepted")
        self.assertEqual(lifecycle["states"]["run_conversion"], "replay_accepted")

        with self.assertRaisesRegex(ValueError, "shadow monitoring"):
            module.resolve_calibration_lifecycle(
                acceptance=manifest,
                approval=None,
                expected=expected_lineage(),
                promotion_eligible={"first_five": True},
            )

    def test_v1_reader_preserves_schema_without_silent_upgrade(self):
        module = _module(self)
        original = {
            "schema_version": "v2-live-game.v1",
            "game_id": "20260721-AWAY-HOME-01",
            "game_date": "2026-07-21",
            "status": "projected",
            "market_status": "available",
        }

        normalized = module.normalize_live_game_artifact(original)

        self.assertEqual(normalized["schema_version"], "v2-live-game.v1")
        self.assertEqual(normalized["source_schema_version"], "v2-live-game.v1")
        self.assertEqual(
            {key: normalized[key] for key in original}, original
        )

    def test_v2_reader_rejects_missing_lineage_unknown_keys_and_bool_numbers(self):
        module = _module(self)
        missing = v2_game_artifact()
        missing.pop("calibration_lineage")
        unknown = v2_game_artifact()
        unknown["unknown"] = True
        boolean = v2_game_artifact()
        boolean["calibration_evidence"]["first_five"]["effective_share"] = True

        for value in (missing, unknown, boolean):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    _normalize_v2(module, value)

    def test_v2_reader_rederives_persisted_lifecycle_before_trusting_it(self):
        module = _module(self)
        forged_projection = v2_game_artifact()
        forged_projection["calibration_lifecycle"]["states"][
            "first_five"
        ] = "shadow_monitoring"
        forged_proof = v2_game_artifact()
        forged_proof["priority_context"]["calibration_lifecycle"]["states"][
            "first_five"
        ] = "shadow_monitoring"

        for value in (forged_projection, forged_proof):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    _normalize_v2(module, value)

    def test_v2_reader_rejects_incomplete_unavailable_conversion_gate(self):
        module = _module(self)
        incomplete = v2_game_artifact()
        incomplete["calibration_evidence"]["run_conversion"].pop("away")

        with self.assertRaisesRegex(ValueError, "run-conversion"):
            _normalize_v2(module, incomplete)

    def test_v2_reader_rejects_incomplete_sources_and_post_pitch_evidence(self):
        module = _module(self)
        incomplete = v2_game_artifact()
        incomplete["calibration_lineage"]["source_sha256"] = [SHA_A]
        late = v2_game_artifact()
        late["provenance"]["source_timestamps"]["sources"][SHA_A][
            "captured_at"
        ] = "2026-07-21T18:30:00+09:00"

        for value, message in ((incomplete, "source"), (late, "first pitch")):
            with self.subTest(message=message):
                with self.assertRaisesRegex(ValueError, message):
                    _normalize_v2(module, value)

    def test_v2_reader_rejects_synchronized_source_deletion(self):
        module = _module(self)
        artifact = v2_game_artifact()
        artifact["provenance"]["source_hashes"] = [SHA_A]
        artifact["calibration_lineage"]["source_sha256"] = [SHA_A]

        with self.assertRaisesRegex(ValueError, "source"):
            _normalize_v2(module, artifact)

    def test_v2_reader_rejects_empty_source_timestamps(self):
        module = _module(self)
        artifact = v2_game_artifact()
        artifact["provenance"]["source_timestamps"] = {}

        with self.assertRaisesRegex(ValueError, "source.*timestamp"):
            _normalize_v2(module, artifact)

    def test_v2_reader_rejects_unbound_handoff_and_projection_checksum(self):
        module = _module(self)
        missing_handoff = v2_game_artifact()
        missing_handoff["calibration_evidence"]["handoff"]["home"] = {}
        wrong_handoff_hash = v2_game_artifact()
        wrong_handoff_hash["calibration_evidence"]["handoff"]["away"][
            "artifact_sha256"
        ] = SHA_C
        forged_projection = v2_game_artifact()
        forged_projection["baseball_projection"] = {"forged": True}

        for value, message in (
            (missing_handoff, "handoff"),
            (wrong_handoff_hash, "handoff"),
            (forged_projection, "checksum"),
        ):
            with self.subTest(message=message):
                with self.assertRaisesRegex(ValueError, message):
                    _normalize_v2(module, value)

    def test_v2_reader_rejects_unavailable_gate_for_accepted_conversion(self):
        module = _module(self)
        artifact = v2_game_artifact()
        manifest = acceptance_manifest(
            first_five="deferred", handoff="passed", run_conversion="passed"
        )
        proof = module.resolve_calibration_lifecycle(
            acceptance=manifest,
            approval=None,
            expected=expected_lineage(),
        )
        artifact["priority_context"]["calibration_lifecycle"] = proof
        artifact["calibration_lifecycle"] = module.compact_lifecycle(
            proof,
            expected=expected_lineage(),
            scheduled_first_pitch=artifact["scheduled_first_pitch"],
            max_age_days=30,
        )
        artifact["calibration_lineage"]["acceptance_sha256"] = manifest["sha256"]
        artifact["calibration_lineage"]["artifact_sha256"][
            "run_conversion"
        ] = SHA_C

        with self.assertRaisesRegex(ValueError, "run-conversion"):
            _normalize_v2(module, artifact)

    def test_v2_slate_requires_exact_hash_and_schema_bound_game_rows(self):
        module = _module(self)
        base = {
            "schema_version": "v2-live-slate.v2",
            "game_date": "2026-07-21",
            "mode": "replay",
            "artifact_root": "/tmp/live",
            "projected": 1,
            "blocked": 0,
            "market_partial": 0,
            "counts": {"projected": 1, "blocked": 0, "market_partial": 0},
            "games": {
                "20260721-AWAY-HOME-01": {
                    "game_id": "20260721-AWAY-HOME-01",
                    "status": "projected",
                    "market_status": "available",
                    "prospective_eligible": True,
                    "artifact_path": (
                        "/tmp/live/2026-07-21/"
                        "20260721-AWAY-HOME-01.json"
                    ),
                    "artifact_hash": SHA_A,
                    "artifact_schema_version": "v2-live-game.v2",
                    "baseball_hash": SHA_B,
                    "draw_hash": SHA_C,
                    "data_quality": {},
                    "shadow": {},
                }
            },
            "shadow": {},
        }
        base["slate_hash"] = _live_hash(base)
        module.normalize_live_slate_artifact(base)

        embedded = deepcopy(base)
        row = embedded["games"]["20260721-AWAY-HOME-01"]
        row.clear()
        row["artifact"] = {"schema_version": "evil"}
        embedded["slate_hash"] = _live_hash(
            {key: value for key, value in embedded.items() if key != "slate_hash"}
        )
        with self.assertRaisesRegex(ValueError, "slate game"):
            module.normalize_live_slate_artifact(embedded)

    def test_v2_slate_rejects_unbound_rows_and_malformed_top_level_values(self):
        module = _module(self)
        base = {
            "schema_version": "v2-live-slate.v2",
            "game_date": "2026-07-21",
            "mode": "replay",
            "artifact_root": "/tmp/live",
            "projected": 0,
            "blocked": 1,
            "market_partial": 0,
            "counts": {"projected": 0, "blocked": 1, "market_partial": 0},
            "games": {
                "20260721-AWAY-HOME-01": {
                    "game_id": "20260721-AWAY-HOME-01",
                    "status": "blocked",
                    "market_status": "not_evaluated",
                    "prospective_eligible": False,
                    "artifact_path": None,
                    "error": {"type": "ValueError", "message": "blocked"},
                    "shadow": {},
                }
            },
            "shadow": {},
        }
        base["slate_hash"] = _live_hash(base)
        with self.assertRaisesRegex(ValueError, "artifact"):
            module.normalize_live_slate_artifact(base)

        projected = deepcopy(base)
        projected.update(
            {
                "projected": 1,
                "blocked": 0,
                "market_partial": 0,
                "counts": {
                    "projected": 1,
                    "blocked": 0,
                    "market_partial": 0,
                },
            }
        )
        row = projected["games"]["20260721-AWAY-HOME-01"]
        row.update(
            {
                "status": "projected",
                "market_status": "available",
                "prospective_eligible": True,
                "artifact_path": (
                    "/tmp/live/2026-07-21/"
                    "20260721-AWAY-HOME-01.json"
                ),
                "artifact_hash": SHA_A,
                "artifact_schema_version": "v2-live-game.v2",
                "baseball_hash": SHA_B,
                "draw_hash": SHA_C,
                "data_quality": {},
            }
        )
        row.pop("error")
        cases = (
            ("game_date", True),
            ("game_date", "2026-7-21"),
            ("mode", True),
            ("mode", "invalid"),
            ("artifact_root", True),
            ("artifact_root", "relative/path"),
        )
        for field, value in cases:
            with self.subTest(field=field, value=value):
                invalid = deepcopy(projected)
                invalid[field] = value
                invalid["slate_hash"] = _live_hash(
                    {
                        key: item
                        for key, item in invalid.items()
                        if key != "slate_hash"
                    }
                )
                with self.assertRaises(ValueError):
                    module.normalize_live_slate_artifact(invalid)

        invalid_market = deepcopy(projected)
        invalid_market["games"]["20260721-AWAY-HOME-01"][
            "market_status"
        ] = True
        invalid_market["market_partial"] = 1
        invalid_market["counts"]["market_partial"] = 1
        invalid_market["slate_hash"] = _live_hash(
            {
                key: item
                for key, item in invalid_market.items()
                if key != "slate_hash"
            }
        )
        with self.assertRaisesRegex(ValueError, "market status"):
            module.normalize_live_slate_artifact(invalid_market)

    def test_hostile_mapping_iteration_is_a_domain_error(self):
        module = _module(self)

        class HostileItems(Mapping):
            def __getitem__(self, key):
                raise RuntimeError("hostile")

            def __iter__(self):
                raise RuntimeError("hostile")

            def __len__(self):
                return 1

            def items(self):
                def rows():
                    yield "safe", 1
                    raise RuntimeError("hostile")

                return rows()

        with self.assertRaisesRegex(ValueError, "materialized"):
            module.canonical_json_bytes(HostileItems())


if __name__ == "__main__":
    unittest.main()
